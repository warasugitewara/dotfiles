#!/usr/bin/env nu
# libldacdec (非公式のリバースエンジニアリング実装) を取得して ldacdec.dll をビルドする。
#
#   nu build-ldacdec.nu
#
# コミットは Arch の AUR (libldacdec) と同じものに固定している。
# 必要なもの: git, MinGW-w64 の gcc (scoop install gcc)

const REPO = "https://github.com/anonymix007/libldacdec.git"
const COMMIT = "c90094b15e25aef0e47c6d775fa94aceb36cabbc"
const SOURCES = [libldacdec.c bit_allocation.c huffCodes.c bit_reader.c utility.c imdct.c spectrum.c]

def main [] {
    let src = ($env.LOCALAPPDATA | path join "ldac-rx" "build" "libldacdec")
    let out = ($env.FILE_PWD | path join "ldacdec.dll")

    if not ($src | path exists) {
        mkdir ($src | path dirname)
        ^git clone --quiet $REPO $src
    }
    ^git -C $src fetch --quiet origin $COMMIT
    ^git -C $src checkout --quiet --detach $COMMIT

    # -march=native はこの CPU 専用になる。別の PC へ DLL を持っていかない前提
    cd $src
    (^gcc -O3 -march=native -std=gnu11 -DDOUBLE64 $"-DVERSION=\"($COMMIT | str substring 0..6)\""
        -Wall -Wno-unused-parameter -shared -static-libgcc
        -o $out ...$SOURCES -lm)

    print $"ビルドした: ($out)"
}
