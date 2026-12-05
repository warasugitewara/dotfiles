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
5. `nu pair.nu` — 120 秒間だけペアリングを受け付ける。その間にスマホから「W-PC LDAC」とペアリングし、
   開発者向けオプションで LDAC / 音質優先にする

別のドングルを使うときは `--transport usb:VID:PID` を変える（`uv run bumble-usb-probe` で確認）。

## ファイル

| 場所 | 内容 |
|---|---|
| `ldac_rx.py` | 本体。ドングルが無い・抜けた・スリープ復帰のときは 5 秒ごとに再試行する |
| `build-ldacdec.nu` / `ldacdec.dll` | デコーダのビルドと成果物（DLL は追跡しない） |
| `install-task.nu` | タスク登録。`--uninstall` で解除 |
| `pair.nu` | 常駐側にペアリング受付を 120 秒間開かせる |
| `%LOCALAPPDATA%\ldac-rx\keys.json` | ペアリング鍵（**リポに入れない**） |
| `%LOCALAPPDATA%\ldac-rx\ldac-rx.log` | ログ（スマホの MAC が出るためリポに入れない） |

## セキュリティ

- **ペアリング**: スピーカーには入出力手段が無いので Just Works（MITM 保護なし）。代わりに
  普段は発見不可で、登録済みの機器だけ接続を受け付ける（未登録は即切断）。ペアリング（鍵の新規作成・
  上書き）は `pair.nu` の 120 秒窓の中だけ許可し、1 台ペアリングすると閉じる。登録済みアドレスを
  偽装してペアリングをやり直す相手も、窓の外なら拒否される。接続から 15 秒以内に暗号化されない相手は
  切断し、暗号化済みと確認できた接続の音声だけをデコードする
- **デコーダ**: libldacdec は入力長を検査せず、ヘッダのサンプルレート番号 4〜7 やチャンネル設定 3 で
  表の範囲外を読む。`ldac_rx.py` 側でフレームヘッダを検証し、ゼロ埋めの固定バッファに写してから渡す。
  不正なフレームを含むパケットは丸ごと捨てる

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
