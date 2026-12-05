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
from bumble.pairing import PairingConfig
from bumble.rtp import MediaPacket
from bumble.transport import open_transport

HERE = pathlib.Path(__file__).resolve().parent
DATA_DIR = pathlib.Path(os.environ.get("LOCALAPPDATA", pathlib.Path.home())) / "ldac-rx"
RETRY_SECONDS = 5

log = logging.getLogger("ldac_rx")

# LDAC (Sony) の A2DP vendor codec 定義
LDAC_VENDOR_ID = 0x0000012D
LDAC_CODEC_ID = 0x00AA
LDAC_SF = {0x20: 44100, 0x10: 48000, 0x08: 88200, 0x04: 96000}
LDAC_CM_STEREO = 0x01

LDACBT_SMPL_FMT_F32 = 5
CHANNELS = 2
BYTES_PER_FRAME = 4 * CHANNELS  # float32 stereo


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
            ctypes.c_char_p,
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
        self._pcm = ctypes.create_string_buffer(256 * BYTES_PER_FRAME * 4)
        self._used = ctypes.c_int(0)
        self._pcm_sz = ctypes.c_int(0)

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
        """RTP ペイロード中の LDAC フレーム列 (先頭 1 バイトのヘッダは除去済み) を PCM にする."""
        if self._handle is None:
            return b""
        out = bytearray()
        offset = 0
        n = len(data)
        while offset < n:
            chunk = data[offset:]
            rc = self._lib.ldacBT_decode(
                self._handle,
                chunk,
                self._pcm,
                LDACBT_SMPL_FMT_F32,
                len(chunk),
                ctypes.byref(self._used),
                ctypes.byref(self._pcm_sz),
            )
            used = self._used.value
            if rc != 0 or used <= 0:
                log.debug("decode error rc=%d used=%d at %d/%d", rc, used, offset, n)
                break
            out += self._pcm.raw[: self._pcm_sz.value]
            offset += used
        return bytes(out)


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

        self.stream = sd.RawOutputStream(
            samplerate=rate,
            channels=CHANNELS,
            dtype="float32",
            device=index,
            latency=self.latency,
            extra_settings=extra,
            callback=callback,
        )
        self.stream.start()
        log.info(
            "出力開始: %s @ %d Hz (出力遅延 %.0f ms + 先行バッファ %d ms)",
            sd.query_devices(index)["name"],
            rate,
            self.stream.latency * 1000,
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

    def on_rtp_packet(self, packet: MediaPacket) -> None:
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
        device.pairing_config_factory = lambda connection: PairingConfig(mitm=False)
        await device.power_on()

        async def set_scan(enabled: bool) -> None:
            # 接続中は inquiry scan / page scan を止めて、無線の時間を受信に回す
            await device.set_discoverable(enabled)
            await device.set_connectable(enabled)

        def on_connection(connection) -> None:
            log.info("接続: %s", connection.peer_address)
            loop = asyncio.get_running_loop()
            loop.create_task(set_scan(False))
            if args.diag:
                loop.create_task(rssi_loop(device, connection))

            def on_disconnection(reason) -> None:
                log.info("切断 (reason=%s)", reason)
                player.stop()
                loop.create_task(set_scan(True))

            connection.on("disconnection", on_disconnection)

        device.on("connection", on_connection)
        Listener.for_device(device).on("connection", ldac.on_avdtp_connection)

        await set_scan(True)
        log.info(
            "待機中: '%s' (%s)",
            args.name,
            device.public_address.to_string(with_type_qualifier=False),
        )
        await hci_source.terminated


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
