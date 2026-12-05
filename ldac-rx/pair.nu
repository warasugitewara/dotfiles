#!/usr/bin/env nu
# 常駐中の ldac_rx.py に、新しい機器のペアリング受付を 120 秒間だけ開かせる。
#
#   nu pair.nu
#
# 普段は登録済みの機器しか接続できない。受付中だけ発見可能になり、1 台受け付けると閉じる。

def main [] {
    let dir = ($env.LOCALAPPDATA | path join "ldac-rx")
    mkdir $dir
    "" | save --force ($dir | path join "pair-request")
    print "ペアリング受付を要求した。数秒以内に 120 秒間、発見可能になる"
    print $"確認: open ($dir | path join 'ldac-rx.log') | lines | last 3"
}
