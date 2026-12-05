"""LDAC A2DP sink for Windows.

専用の USB Bluetooth ドングル (WinUSB に差し替え済み) を Bumble で直接動かし、
スマホから LDAC で受けた音声を libldacdec でデコードして WASAPI に出す。
内蔵 Bluetooth は Windows がそのまま使い続ける。

    uv run --project ~/.config/ldac-rx ldac_rx.py [--diag]

ペアリング鍵とログは %LOCALAPPDATA%\\ldac-rx に置く (リポには入れない)。
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import logging.handlers
import os
import pathlib
import sys
import threading
import time

import sounddevice as sd

from bumble.a2dp import (
    A2DP_NON_A2DP_CODEC_TYPE,
    VendorSpecificMediaCodecInformation,
    make_audio_sink_service_sdp_records,
)
from bumble.avdtp import AVDTP_AUDIO_MEDIA_TYPE, Listener, MediaCodecCapabilities
from bumble.device import Device, DeviceConfiguration
from bumble.pairing import PairingConfig, PairingDelegate
from bumble.rtp import MediaPacket
from bumble.transport import open_transport

HERE = pathlib.Path(__file__).resolve().parent
DATA_DIR = pathlib.Path(os.environ.get("LOCALAPPDATA", pathlib.Path.home())) / "ldac-rx"
RETRY_SECONDS = 5
PAIR_REQUEST = DATA_DIR / "pair-request"  # pair.nu が作る。常駐側が見つけたら窓を開いて消す
PAIR_WINDOW_SECONDS = 120
ENCRYPTION_TIMEOUT_SECONDS = 15

log = logging.getLogger("ldac_rx")

# LDAC (Sony) の A2DP vendor codec 定義
LDAC_VENDOR_ID = 0x0000012D
LDAC_CODEC_ID = 0x00AA
LDAC_SF = {0x20: 44100, 0x10: 48000, 0x08: 88200, 0x04: 96000}
LDAC_CM_STEREO = 0x01

LDACBT_SMPL_FMT_F32 = 5
CHANNELS = 2
BYTES_PER_FRAME = 4 * CHANNELS  # float32 stereo

# LDAC フレームヘッダ (MSB first): syncword 8 / sample rate id 3 / channel config 2 / frame length-1 9 / status 2
LDAC_SYNCWORD = 0xAA
LDAC_HEADER_BYTES = 3
LDAC_MAX_SAMPLE_RATE_ID = 3  # libldacdec の表は 4 要素 (44.1/48/88.2/96k)。4-7 は範囲外を読む
LDAC_STEREO_CHANNEL_CONFIGS = (1, 2)  # 0=mono / 1=dual / 2=stereo。表は 3 要素で 3 は範囲外
LDAC_MAX_FRAME_SAMPLES = 256
MAX_PCM_BYTES = LDAC_MAX_FRAME_SAMPLES * BYTES_PER_FRAME
# libldacdec は入力長を見ずに読み進め、PeekInt は数バイト先読みする。
# 1 フレームずつゼロ埋めの固定バッファへ写してから渡し、読み過ぎてもこの中に収める
DECODER_INPUT_BYTES = 4096


def parse_ldac_header(data: bytes, offset: int) -> int | None:
    """offset のフレームヘッダを検証し、フレーム全体のバイト数を返す。不正なら None."""
    if len(data) - offset < LDAC_HEADER_BYTES:
        return None
    b0, b1, b2 = data[offset], data[offset + 1], data[offset + 2]
    if b0 != LDAC_SYNCWORD:
        return None
    sample_rate_id = b1 >> 5
    channel_config = (b1 >> 3) & 0x03
    frame_length = (((b1 & 0x07) << 6) | (b2 >> 2)) + 1
    if sample_rate_id > LDAC_MAX_SAMPLE_RATE_ID:
        return None
    if channel_config not in LDAC_STEREO_CHANNEL_CONFIGS:
        return None
    total = LDAC_HEADER_BYTES + frame_length
    if total > len(data) - offset:
        return None
    return total


# ----------------------------------------------------------------------------
# デコーダ
# ----------------------------------------------------------------------------
class LdacDecoder:
    def __init__(self, dll_path: pathlib.Path) -> None:
        if not dll_path.exists():
            raise SystemExit(f"{dll_path} が無い。build-ldacdec.nu でビルドする")
        lib = ctypes.CDLL(str(dll_path))
        lib.ldacBT_get_handle.restype = ctypes.c_void_p
        lib.ldacBT_get_handle.argtypes = []
        lib.ldacBT_init_handle_decode.restype = ctypes.c_int
        lib.ldacBT_init_handle_decode.argtypes = [ctypes.c_void_p] + [ctypes.c_int] * 5
        lib.ldacBT_decode.restype = ctypes.c_int
        lib.ldacBT_decode.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.ldacBT_free_handle.restype = None
        lib.ldacBT_free_handle.argtypes = [ctypes.c_void_p]
        self._lib = lib
        self._handle: int | None = None
        self._input = ctypes.create_string_buffer(DECODER_INPUT_BYTES)
        # 検証済みヘッダなら最大 MAX_PCM_BYTES。余裕を持たせて 4 倍確保する
        self._pcm = ctypes.create_string_buffer(MAX_PCM_BYTES * 4)
        self._used = ctypes.c_int(0)
        self._pcm_sz = ctypes.c_int(0)
        self.rejected = 0

    def reset(self) -> None:
        if self._handle is not None:
            self._lib.ldacBT_free_handle(self._handle)
            self._handle = None
        handle = self._lib.ldacBT_get_handle()
        if not handle:
            raise RuntimeError("ldacBT_get_handle failed")
        rc = self._lib.ldacBT_init_handle_decode(handle, 0, 0, 0, 0, 0)
        if rc != 0:
            raise RuntimeError(f"ldacBT_init_handle_decode failed: {rc}")
        self._handle = handle

    def decode(self, data: bytes) -> bytes:
        """RTP ペイロード中の LDAC フレーム列 (先頭 1 バイトのヘッダは除去済み) を PCM にする.

        入力は無線で届いた信頼できないデータ。ヘッダを検証できたフレームだけを
        固定バッファに写してデコーダへ渡し、1 つでも不正ならパケットごと捨てる。
        """
        if self._handle is None:
            return b""
        out = bytearray()
        offset = 0
        n = len(data)
        while offset < n:
            total = parse_ldac_header(data, offset)
            if total is None or total > DECODER_INPUT_BYTES:
                self._reject("ヘッダ不正", offset, n)
                return b""
            ctypes.memset(self._input, 0, DECODER_INPUT_BYTES)
            ctypes.memmove(self._input, data[offset : offset + total], total)
            rc = self._lib.ldacBT_decode(
                self._handle,
                self._input,
                self._pcm,
                LDACBT_SMPL_FMT_F32,
                total,
                ctypes.byref(self._used),
                ctypes.byref(self._pcm_sz),
            )
            pcm_size = self._pcm_sz.value
            if rc != 0 or self._used.value != total or not 0 < pcm_size <= MAX_PCM_BYTES:
                self._reject(f"デコード失敗 rc={rc} used={self._used.value} pcm={pcm_size}", offset, n)
                return b""
            out += self._pcm.raw[:pcm_size]
            offset += total
        return bytes(out)

    def _reject(self, reason: str, offset: int, n: int) -> None:
        self.rejected += 1
        # 不正パケットが続いてもログが溢れないよう、最初と 100 回ごとだけ出す
        if self.rejected == 1 or self.rejected % 100 == 0:
            log.warning("LDAC パケットを破棄 (%s, %d/%d, 累計 %d)", reason, offset, n, self.rejected)


# ----------------------------------------------------------------------------
# 出力
# ----------------------------------------------------------------------------
class PcmRing:
    """イベントループ (書き手) と PortAudio のコールバック (読み手) の間のバッファ."""

    def __init__(self, prebuffer_bytes: int, max_bytes: int) -> None:
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._prebuffer = prebuffer_bytes
        self._max = max_bytes
        self._primed = False
        self.underruns = 0
        self.dropped = 0

    def write(self, data: bytes) -> None:
        with self._lock:
            self._buf += data
            if len(self._buf) > self._max:
                drop = len(self._buf) - self._prebuffer
                drop -= drop % BYTES_PER_FRAME
                del self._buf[:drop]
                self.dropped += 1
            if not self._primed and len(self._buf) >= self._prebuffer:
                self._primed = True

    def read_into(self, out: memoryview) -> None:
        need = len(out)
        with self._lock:
            if not self._primed:
                out[:] = b"\x00" * need
                return
            have = min(need, len(self._buf))
            out[:have] = self._buf[:have]
            del self._buf[:have]
            if have < need:
                out[have:] = b"\x00" * (need - have)
                self.underruns += 1
                self._primed = False

    def level_ms(self, rate: int) -> float:
        with self._lock:
            return len(self._buf) / BYTES_PER_FRAME / rate * 1000


def resolve_output(hostapi: str, device: str | None) -> tuple[int, sd.WasapiSettings | None]:
    """hostapi 名 (wasapi/mme/...) と任意のデバイス名から出力デバイス番号を決める."""
    apis = sd.query_hostapis()
    api_index = next(
        (i for i, a in enumerate(apis) if hostapi.lower() in a["name"].lower()), None
    )
    if api_index is None:
        raise RuntimeError(f"hostapi が見つからない: {hostapi}")
    if device is not None and device.isdigit():
        index = int(device)
    elif device is not None:
        index = next(
            (
                i
                for i, d in enumerate(sd.query_devices())
                if d["hostapi"] == api_index
                and d["max_output_channels"] >= CHANNELS
                and device.lower() in d["name"].lower()
            ),
            -1,
        )
    else:
        index = apis[api_index]["default_output_device"]
    if index < 0:
        raise RuntimeError(f"出力デバイスが見つからない: {hostapi} / {device}")
    is_wasapi = "wasapi" in apis[api_index]["name"].lower()
    return index, (sd.WasapiSettings(auto_convert=True) if is_wasapi else None)


class Player:
    def __init__(self, hostapi: str, device: str | None, prebuffer_ms: int, latency: float | str) -> None:
        self.hostapi = hostapi
        self.device = device
        self.prebuffer_ms = prebuffer_ms
        self.latency = latency
        self.stream: sd.RawOutputStream | None = None
        self.ring: PcmRing | None = None
        self.rate = 0

    def start(self, rate: int) -> None:
        self.stop()
        # 既定デバイスの変更や DAC の抜き差しに追従するため、毎回 PortAudio を作り直す
        sd._terminate()
        sd._initialize()
        index, extra = resolve_output(self.hostapi, self.device)
        self.rate = rate
        pre = rate * self.prebuffer_ms // 1000 * BYTES_PER_FRAME
        ring = PcmRing(pre, pre * 4)
        self.ring = ring

        def callback(outdata, frames, time_info, status) -> None:  # noqa: ARG001
            ring.read_into(memoryview(outdata).cast("B"))

        stream = sd.RawOutputStream(
            samplerate=rate,
            channels=CHANNELS,
            dtype="float32",
            device=index,
            latency=self.latency,
            extra_settings=extra,
            callback=callback,
        )
        stream.start()
        self.stream = stream
        log.info(
            "出力開始: %s @ %d Hz (出力遅延 %.0f ms + 先行バッファ %d ms)",
            sd.query_devices(index)["name"],
            rate,
            stream.latency * 1000,
            self.prebuffer_ms,
        )

    def stop(self) -> None:
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except sd.PortAudioError as error:
                log.debug("stream close: %s", error)
            self.stream = None
        self.ring = None

    def write(self, pcm: bytes) -> None:
        if self.ring is not None:
            self.ring.write(pcm)


# ----------------------------------------------------------------------------
# 診断 (--diag)
# ----------------------------------------------------------------------------
class UsbInStats:
    """bulk IN 転送の完了間隔。ホスト側の受信が詰まっているかの切り分け用."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last = 0.0
        self.count = 0
        self.max_gap_ms = 0.0
        self.gaps_over_10ms = 0

    def record(self, now: float) -> None:
        with self.lock:
            if self.last:
                gap = (now - self.last) * 1000
                self.max_gap_ms = max(self.max_gap_ms, gap)
                if gap > 10:
                    self.gaps_over_10ms += 1
            self.last = now
            self.count += 1

    def take(self) -> str:
        with self.lock:
            s = f"USB IN {self.count} 回 / 最大間隔 {self.max_gap_ms:.1f} ms / 10ms 超 {self.gaps_over_10ms} 回"
            self.count = self.gaps_over_10ms = 0
            self.max_gap_ms = 0.0
            return s


USB_STATS: UsbInStats | None = None


def enable_diag() -> None:
    """Bumble の USB 受信とリンク関連 HCI イベントに計測・ログを差し込む."""
    global USB_STATS
    from bumble import hci
    from bumble.host import Host
    from bumble.transport import usb as busb

    USB_STATS = UsbInStats()
    stats = USB_STATS
    orig_cb = busb.UsbPacketSource.transfer_callback

    def transfer_callback(self, transfer):
        if transfer.getUserData() == hci.HCI_ACL_DATA_PACKET:
            stats.record(time.perf_counter())
        orig_cb(self, transfer)

    def on_max_slots(self, event) -> None:
        log.info("Max Slots Change: lmp_max_slots=%d", event.lmp_max_slots)

    def on_mode_change(self, event) -> None:
        log.info("Mode Change: mode=%s interval=%s", event.current_mode, event.interval)
        orig_mode_change(self, event)

    orig_mode_change = Host.on_hci_mode_change_event
    busb.UsbPacketSource.transfer_callback = transfer_callback
    Host.on_hci_max_slots_change_event = on_max_slots
    Host.on_hci_mode_change_event = on_mode_change


async def rssi_loop(device: Device, connection) -> None:
    from bumble.hci import HCI_Read_RSSI_Command

    while connection.handle in device.connections:
        try:
            rp = await device.send_sync_command(HCI_Read_RSSI_Command(handle=connection.handle))
            log.info("  RSSI %d", rp.rssi)
        except Exception as error:  # 診断用なので失敗しても続行
            log.debug("RSSI 取得失敗: %s", error)
        await asyncio.sleep(5)


# ----------------------------------------------------------------------------
# A2DP sink
# ----------------------------------------------------------------------------
class LdacSink:
    def __init__(self, player: Player, decoder: LdacDecoder) -> None:
        self.player = player
        self.decoder = decoder
        # admit() で「登録済み (または窓内で新規) かつ暗号化済み」と確認した ACL ハンドル。
        # ここに無い接続から来た音声はデコーダに渡さない
        self.admitted: set[int] = set()
        self.connection = None
        self.dropped_unadmitted = 0
        self.rate = 0
        self.packets = 0
        self.bytes = 0
        self._last_stat = time.monotonic()

    @staticmethod
    def capabilities() -> MediaCodecCapabilities:
        sf_mask = 0
        for bit in LDAC_SF:
            sf_mask |= bit
        return MediaCodecCapabilities(
            media_type=AVDTP_AUDIO_MEDIA_TYPE,
            media_codec_type=A2DP_NON_A2DP_CODEC_TYPE,
            media_codec_information=VendorSpecificMediaCodecInformation(
                vendor_id=LDAC_VENDOR_ID,
                codec_id=LDAC_CODEC_ID,
                value=bytes([sf_mask, LDAC_CM_STEREO]),
            ),
        )

    def on_avdtp_connection(self, protocol) -> None:
        self.connection = protocol.l2cap_channel.connection
        sink = protocol.add_sink(self.capabilities())
        sink.on("configuration", lambda: self.on_configuration(sink.configuration))
        sink.on("start", self.on_start)
        sink.on("suspend", self.on_stop)
        sink.on("stop", self.on_stop)
        sink.on("rtp_packet", self.on_rtp_packet)

    def on_configuration(self, config) -> None:
        for cap in config:
            info = getattr(cap, "media_codec_information", None)
            if isinstance(info, VendorSpecificMediaCodecInformation):
                sf_bit = info.value[0] if info.value else 0
                self.rate = LDAC_SF.get(sf_bit, 0)
                log.info("コーデック設定: LDAC %d Hz", self.rate)

    def on_start(self) -> None:
        try:
            self.decoder.reset()
            self.player.start(self.rate or 48000)
        except Exception:
            log.exception("再生開始に失敗")
        self.packets = self.bytes = 0
        self._last_stat = time.monotonic()

    def on_stop(self) -> None:
        log.info("停止/サスペンド")
        self.player.stop()

    def is_trusted(self) -> bool:
        conn = self.connection
        return conn is not None and conn.is_encrypted and conn.handle in self.admitted

    def on_rtp_packet(self, packet: MediaPacket) -> None:
        if not self.is_trusted():
            self.dropped_unadmitted += 1
            if self.dropped_unadmitted == 1 or self.dropped_unadmitted % 500 == 0:
                log.warning("未認証の接続からの音声を破棄 (累計 %d)", self.dropped_unadmitted)
            return
        payload = packet.payload
        if not payload:
            return
        # 先頭 1 バイト: bit7 fragmented / bit6 start / bit5 last / bit0-3 フレーム数
        if payload[0] & 0x80:
            log.debug("断片化パケットは未対応のため破棄")
            return
        self.player.write(self.decoder.decode(payload[1:]))
        self.packets += 1
        self.bytes += len(payload)
        now = time.monotonic()
        if now - self._last_stat >= 5:
            if log.isEnabledFor(logging.DEBUG) or USB_STATS is not None:
                ring = self.player.ring
                log.info(
                    "受信 %.0f kbps / %d pkt / バッファ %.0f ms / underrun %d / drop %d",
                    self.bytes * 8 / (now - self._last_stat) / 1000,
                    self.packets,
                    ring.level_ms(self.player.rate) if ring else 0,
                    ring.underruns if ring else 0,
                    ring.dropped if ring else 0,
                )
                if USB_STATS is not None:
                    log.info("  %s", USB_STATS.take())
            self.packets = self.bytes = 0
            self._last_stat = now


class WindowedPairingDelegate(PairingDelegate):
    """ペアリング (鍵の新規作成・上書き) を受付窓の中だけ許可する.

    登録済みアドレスを偽装した相手がペアリングをやり直して鍵を上書きするのも、ここで止める。
    こちらは NoInputNoOutput なので Just Works は confirm(auto=True) に来る。
    PIN を使う旧式ペアリングは既定の get_string() が None を返して拒否される。
    """

    def __init__(self, is_open) -> None:
        super().__init__()
        self._is_open = is_open

    def _decide(self, what: str) -> bool:
        if self._is_open():
            return True
        log.warning("受付窓の外のペアリング要求を拒否 (%s)。ペアリングするなら pair.nu", what)
        return False

    async def accept(self) -> bool:
        return self._decide("accept")

    async def confirm(self, auto: bool = False) -> bool:
        return self._decide("confirm")

    async def compare_numbers(self, number: int, digits: int) -> bool:
        return self._decide("compare_numbers")


async def run_once(args: argparse.Namespace, ldac: LdacSink, player: Player) -> None:
    """ドングルを開いて待ち受ける。ドングルが抜ける等でトランスポートが終わったら戻る."""
    async with await open_transport(args.transport) as (hci_source, hci_sink):
        config = DeviceConfiguration()
        config.name = args.name
        config.class_of_device = 0x240414  # Audio / Loudspeaker
        config.keystore = f"JsonKeyStore:{DATA_DIR / 'keys.json'}"
        config.classic_enabled = True
        config.le_enabled = False
        device = Device.from_config_with_hci(config, hci_source, hci_sink)
        device.sdp_service_records = {
            0x00010001: make_audio_sink_service_sdp_records(0x00010001)
        }
        # スピーカーには入出力手段が無いため Just Works しか使えない (MITM 保護なし)。
        # その代わり、ペアリングは pair.nu で開く時間窓の中だけ受け付ける
        delegate = WindowedPairingDelegate(lambda: pairing_open())
        device.pairing_config_factory = lambda connection: PairingConfig(mitm=False, delegate=delegate)
        await device.power_on()
        keystore = device.keystore
        if keystore is None:
            raise RuntimeError("keystore を開けない")

        pairing_until = 0.0
        connected = False

        def pairing_open() -> bool:
            return time.monotonic() < pairing_until

        async def apply_scan() -> None:
            # 接続中はスキャンを全部止めて無線の時間を受信に回す。
            # 未接続時は接続だけ受け付け、発見可能にするのはペアリング窓の間だけ
            await device.set_discoverable(not connected and pairing_open())
            await device.set_connectable(not connected)

        async def pairing_watch() -> None:
            nonlocal pairing_until
            was_open = False
            while True:
                if PAIR_REQUEST.exists():
                    PAIR_REQUEST.unlink(missing_ok=True)
                    pairing_until = time.monotonic() + PAIR_WINDOW_SECONDS
                    log.info("ペアリング受付を開始 (%d 秒間、'%s' として発見可能)", PAIR_WINDOW_SECONDS, args.name)
                    await apply_scan()
                if was_open and not pairing_open():
                    log.info("ペアリング受付を終了")
                    await apply_scan()
                was_open = pairing_open()
                await asyncio.sleep(1)

        async def admit(connection) -> None:
            """登録済みの相手か、ペアリング窓の中の相手だけを通し、暗号化を必須にする."""
            peer = str(connection.peer_address)
            bonded = await keystore.get(peer) is not None
            if not bonded and not pairing_open():
                log.warning("未登録の機器を切断: %s (ペアリングするなら pair.nu)", peer)
                await connection.disconnect()
                return
            if not bonded:
                # 窓はペアリング完了 (on_paired) で閉じる。ここで閉じると後続の confirm が拒否される
                log.info("新しい機器のペアリングを待つ: %s", peer)
            # アドレスを偽装しただけの相手は鍵を持たず暗号化できないので、ここで落とす
            for _ in range(ENCRYPTION_TIMEOUT_SECONDS * 10):
                if connection.is_encrypted or connection.handle not in device.connections:
                    break
                await asyncio.sleep(0.1)
            if connection.handle not in device.connections:
                return
            if not connection.is_encrypted:
                log.warning("%d 秒以内に暗号化されなかったため切断: %s", ENCRYPTION_TIMEOUT_SECONDS, peer)
                await connection.disconnect()
                return
            ldac.admitted.add(connection.handle)
            log.info("認証済みとして受け付け: %s", peer)

        def on_connection(connection) -> None:
            nonlocal connected
            log.info("接続: %s", connection.peer_address)
            connected = True
            loop = asyncio.get_running_loop()
            loop.create_task(apply_scan())
            loop.create_task(admit(connection))
            if args.diag:
                loop.create_task(rssi_loop(device, connection))

            def on_paired() -> None:
                nonlocal pairing_until
                if pairing_open():
                    pairing_until = 0.0  # 1 台ペアリングしたら窓を閉じる
                    log.info("ペアリング完了、受付を終了: %s", connection.peer_address)

            connection.on(connection.EVENT_CLASSIC_PAIRING, on_paired)

            def on_disconnection(reason) -> None:
                nonlocal connected
                log.info("切断 (reason=%s)", reason)
                connected = False
                ldac.admitted.discard(connection.handle)
                player.stop()
                loop.create_task(apply_scan())

            connection.on("disconnection", on_disconnection)

        device.on("connection", on_connection)
        Listener.for_device(device).on("connection", ldac.on_avdtp_connection)

        if args.pair:
            pairing_until = time.monotonic() + PAIR_WINDOW_SECONDS
        await apply_scan()
        log.info(
            "待機中: '%s' (%s)%s",
            args.name,
            device.public_address.to_string(with_type_qualifier=False),
            " / ペアリング受付中" if pairing_open() else "",
        )
        watcher = asyncio.get_running_loop().create_task(pairing_watch())
        try:
            await hci_source.terminated
        finally:
            watcher.cancel()


def setup_logging(verbose: bool) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname).1s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(
            DATA_DIR / "ldac-rx.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
    ]
    if sys.stderr is not None:  # pythonw では stderr が無い
        handlers.append(logging.StreamHandler())
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in handlers:
        h.setFormatter(fmt)
        root.addHandler(h)
    logging.getLogger("bumble").setLevel(logging.INFO if verbose else logging.ERROR)


async def main() -> None:
    ap = argparse.ArgumentParser(description="LDAC A2DP sink (Bumble + libldacdec)")
    ap.add_argument("--transport", default="usb:10D7:B012", help="Bumble のトランスポート名")
    ap.add_argument("--name", default="W-PC LDAC", help="スマホに見える名前")
    ap.add_argument("--hostapi", default="wasapi", help="wasapi / mme / wdm-ks など")
    ap.add_argument("--device", default=None, help="出力デバイス名の一部か番号 (既定: hostapi の既定)")
    ap.add_argument("--prebuffer-ms", type=int, default=80)
    ap.add_argument("--latency", default="low", help="PortAudio の出力遅延 (low/high/秒数)")
    ap.add_argument("--diag", action="store_true", help="受信レート・USB 受信間隔・RSSI をログに出す")
    ap.add_argument("--pair", action="store_true", help=f"起動から {PAIR_WINDOW_SECONDS} 秒間ペアリングを受け付ける")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    setup_logging(args.verbose)
    if args.diag:
        enable_diag()

    latency: float | str = args.latency
    try:
        latency = float(args.latency)
    except ValueError:
        pass

    player = Player(args.hostapi, args.device, args.prebuffer_ms, latency)
    ldac = LdacSink(player, LdacDecoder(HERE / "ldacdec.dll"))

    last_error = ""
    while True:
        try:
            await run_once(args, ldac, player)
            log.warning("ドングルとの通信が切れた。%d 秒後に再接続する", RETRY_SECONDS)
            last_error = ""
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            if message != last_error:  # ドングルが無い間に同じログを繰り返さない
                log.warning("ドングルを開けない (%s)。%d 秒ごとに再試行する", message, RETRY_SECONDS)
                last_error = message
        player.stop()
        await asyncio.sleep(RETRY_SECONDS)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
