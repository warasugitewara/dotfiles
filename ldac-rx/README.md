# ldac-rx

Windows でスマホの音を **LDAC で受けて** 再生する A2DP sink。

Windows の Bluetooth スタックは LDAC をデコードできず、同時に動かせるアダプタも 1 台だけ。
そこで専用の USB ドングルを Windows から切り離し（WinUSB）、Python 製の Bluetooth スタック
[Bumble](https://github.com/google/bumble) で直接動かす。デコードは非公式実装
[libldacdec](https://github.com/anonymix007/libldacdec)（Arch の AUR と同じコミット）。

```
スマホ ─LDAC─▶ USB ドングル (WinUSB) ─▶ Bumble ─▶ libldacdec ─▶ WASAPI (既定の出力)
内蔵 Bluetooth はそのまま Windows が使う
```

## セットアップ

1. **ドングルを WinUSB に差し替える**: [Zadig](https://zadig.akeo.ie/) で
   Options → List All Devices → 対象ドングル（例: `10D7 B012` の "general adapter"）→ WinUSB → Replace Driver。
   **内蔵の Intel Wireless Bluetooth を選ばないこと。**
2. `nu build-ldacdec.nu` — `ldacdec.dll` をビルド（git と MinGW の gcc が必要）
3. `uv sync` — `.venv` を作る
4. `nu install-task.nu` — ログオン時に自動起動するタスク「LDAC Receiver」を登録して起動
5. スマホから「W-PC LDAC」とペアリングし、開発者向けオプションで LDAC / 音質優先にする

別のドングルを使うときは `--transport usb:VID:PID` を変える（`uv run bumble-usb-probe` で確認）。

## ファイル

| 場所 | 内容 |
|---|---|
| `ldac_rx.py` | 本体。ドングルが無い・抜けた・スリープ復帰のときは 5 秒ごとに再試行する |
| `build-ldacdec.nu` / `ldacdec.dll` | デコーダのビルドと成果物（DLL は追跡しない） |
| `install-task.nu` | タスク登録。`--uninstall` で解除 |
| `%LOCALAPPDATA%\ldac-rx\keys.json` | ペアリング鍵（**リポに入れない**） |
| `%LOCALAPPDATA%\ldac-rx\ldac-rx.log` | ログ（スマホの MAC が出るためリポに入れない） |

## 調べるとき

```nu
nu install-task.nu --uninstall           # 常駐を止める（ドングルを掴んだままになるため）
uv run ldac_rx.py --diag                 # 受信レート・USB 受信間隔・RSSI を 5 秒ごとに表示
nu install-task.nu                       # 戻す
```

## 実測（2026-12-06、UGREEN BT5.3 = Actions ATS 系、SMSL USB DAC、96kHz）

- 遅延: 約 225ms（`--prebuffer-ms 60` 時。既定は 80ms）。Arch (PipeWire) は約 252ms
- 負荷: CPU 1 コアの約 4%、メモリ約 56MB
- ビットレート: 990kbps に設定しても 500〜990kbps で揺れる（スマホ側の ABR）。
  USB 受信・CPU・電波強度・待ち受けスキャンは原因でないことを確認済み。ドングル側の無線性能の可能性が高い

## 元に戻す

1. `nu install-task.nu --uninstall`
2. デバイスマネージャーでドングルを「デバイスのアンインストール（ドライバーも削除）」→ 挿し直すと Windows 標準の Bluetooth ドライバに戻る
3. `%LOCALAPPDATA%\ldac-rx` と、この ldac-rx フォルダを消す
