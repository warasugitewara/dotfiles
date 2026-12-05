#!/usr/bin/env nu
# ldac_rx.py をタスクスケジューラに登録する（管理者権限は不要）。
#
#   nu install-task.nu              登録して即起動（既存タスクがあれば作り直す）
#   nu install-task.nu --uninstall  停止して登録解除
#
# ログオン時に pythonw で起動して常駐する（ウィンドウは出ない）。
# ドングルの抜き差しやスリープ復帰はスクリプト側で再試行する。
# それでも異常終了した場合は 1 分後に再起動する。

const TASK_NAME = "LDAC Receiver"

def build-xml [user: string] {
    let dir = $env.FILE_PWD
    let pythonw = ($dir | path join ".venv" "Scripts" "pythonw.exe")
    let script = ($dir | path join "ldac_rx.py")

    $"<?xml version=\"1.0\" encoding=\"UTF-16\"?>
<Task version=\"1.4\" xmlns=\"http://schemas.microsoft.com/windows/2004/02/mit/task\">
  <RegistrationInfo>
    <Description>専用 USB ドングルでスマホから LDAC を受けて再生する（~/.config/ldac-rx）</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>($user)</UserId>
      <Delay>PT30S</Delay>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id=\"Author\">
      <UserId>($user)</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>4</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
  </Settings>
  <Actions Context=\"Author\">
    <Exec>
      <Command>($pythonw)</Command>
      <Arguments>\"($script)\"</Arguments>
      <WorkingDirectory>($dir)</WorkingDirectory>
    </Exec>
  </Actions>
</Task>"
}

def main [--uninstall] {
    if $uninstall {
        ^schtasks /End /TN $TASK_NAME
        ^schtasks /Delete /TN $TASK_NAME /F
        print $"タスク '($TASK_NAME)' を削除しました"
        return
    }

    let pythonw = ($env.FILE_PWD | path join ".venv" "Scripts" "pythonw.exe")
    if not ($pythonw | path exists) {
        error make {msg: $"($pythonw) が無い。先に uv sync を実行する"}
    }
    if not ($env.FILE_PWD | path join "ldacdec.dll" | path exists) {
        error make {msg: "ldacdec.dll が無い。先に nu build-ldacdec.nu を実行する"}
    }

    let user = (^whoami | str trim)
    let utf8_path = ($nu.temp-dir | path join "ldac-rx.utf8.xml")
    let xml_path = ($nu.temp-dir | path join "ldac-rx.xml")

    (build-xml $user) | save --force --raw $utf8_path

    # schtasks /XML は UTF-16 しか受け付けないため、PowerShell で再エンコードする
    ^powershell -NoProfile -Command ("[IO.File]::WriteAllText('" + $xml_path
        + "', [IO.File]::ReadAllText('" + $utf8_path
        + "', [Text.Encoding]::UTF8), [Text.Encoding]::Unicode)")

    # 動いている旧版を止めないと、/Run が IgnoreNew で無視されて旧版が動き続ける
    try { ^schtasks /End /TN $TASK_NAME | ignore }
    sleep 2sec  # 旧版がドングルを手放すまで待つ
    ^schtasks /Create /TN $TASK_NAME /XML $xml_path /F
    rm --force $utf8_path $xml_path

    # 登録しただけでは次回ログオンまで動かないので、すぐ起動する
    ^schtasks /Run /TN $TASK_NAME

    print ""
    print $"タスク '($TASK_NAME)' を登録して起動しました。ログ: ($env.LOCALAPPDATA | path join 'ldac-rx' 'ldac-rx.log')"
}
