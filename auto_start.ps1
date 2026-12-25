<#
수집기와 대시보드 자동 실행 관리 (Windows 작업 스케줄러, 관리자 권한 불필요)

    .\auto_start.ps1 install     등록(이미 있으면 갱신) 후 바로 시작
    .\auto_start.ps1 start       다시 켜기
    .\auto_start.ps1 stop        끄기. PC를 다시 켜도 꺼진 상태 유지
    .\auto_start.ps1 status      동작 상태 확인
    .\auto_start.ps1 uninstall   끄고 등록 삭제 (데이터와 로그는 유지)
    .\auto_start.ps1 phone-on    같은 공유기의 휴대폰에서 접속 허용 (PIN 필요)
    .\auto_start.ps1 phone-off   휴대폰 접속 끄기
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('install', 'start', 'stop', 'status', 'uninstall', 'phone-on', 'phone-off')]
    [string]$Command
)
$ErrorActionPreference = 'Stop'
$Port = 8765
$Url = "http://127.0.0.1:$Port"
$FirewallRule = 'PLC-Dashboard-Phone'
$Apps = @(
    @{ Task = 'PLC-Collector'; Name = '수집기'; Script = Join-Path $PSScriptRoot 'collector.py' }
    @{ Task = 'PLC-Dashboard'; Name = '대시보드'; Script = Join-Path $PSScriptRoot 'dashboard.py' }
)

function Get-AppTask($App) { Get-ScheduledTask -TaskPath '\' -TaskName $App.Task -ErrorAction SilentlyContinue }

function Get-AppProcess($App) {
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($App.Script) }
}

function Test-Phone {
    $task = Get-AppTask $Apps[1]
    [bool]($task -and $task.Actions[0].Arguments -match ' --lan$')
}

function Get-Network { Get-NetConnectionProfile | Where-Object { $_.IPv4Connectivity -ne 'Disconnected' } }

function Set-Phone([bool]$On) {
    $app = $Apps[1]
    if ($On) {
        # 규칙 없이 켜면 Windows가 '액세스 허용' 창을 띄우고, 공용 네트워크에서는 열지 않는다
        $rule = Get-NetFirewallRule -Name $FirewallRule -ErrorAction SilentlyContinue
        if (-not $rule -or $rule.Enabled -ne 'True') { throw "방화벽 규칙 $FirewallRule 이(가) 없습니다. 먼저 관리자 PowerShell에서 추가하세요." }
        if (-not (Get-Network | Where-Object { $_.NetworkCategory -eq 'Private' })) { throw '현재 네트워크가 공용입니다. 집 Wi-Fi일 때만 개인 네트워크로 바꾼 뒤 다시 실행하세요.' }
    }
    $enabled = (Get-AppTask $app).State -ne 'Disabled'
    Stop-Task $app
    $old = (Get-AppTask $app).Actions[0]
    $arg = "`"$($app.Script)`"" + $(if ($On) { ' --lan' })
    $action = New-ScheduledTaskAction -Execute $old.Execute -Argument $arg -WorkingDirectory $old.WorkingDirectory
    Set-ScheduledTask -TaskName $app.Task -Action $action | Out-Null
    if ($enabled) {
        Enable-ScheduledTask -TaskName $app.Task | Out-Null
        Start-ScheduledTask -TaskName $app.Task
    }
}

function Show-Phone {
    if (-not (Test-Phone)) { Write-Host '휴대폰 접속: 꺼짐'; return }
    foreach ($net in Get-Network) {
        $ip = (Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $net.InterfaceIndex -ErrorAction SilentlyContinue).IPAddress
        $note = if ($net.NetworkCategory -eq 'Private') { '' } else { '  (공용 네트워크라 방화벽이 막음)' }
        foreach ($a in $ip) { Write-Host "휴대폰 접속: http://${a}:$Port$note" }
    }
    $file = Join-Path $PSScriptRoot 'logs\phone_access.json'
    if (Test-Path $file) { Write-Host "PIN: $((Get-Content $file -Raw -Encoding UTF8 | ConvertFrom-Json).pin)" }
}

function Assert-Installed {
    foreach ($app in $Apps) {
        if (-not (Get-AppTask $app)) { throw "$($app.Name) 작업이 없습니다. 먼저 install을 실행하세요." }
    }
}

function Install-App {
    $python = (Get-Command python -ErrorAction Stop).Source
    $pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
    if (-not (Test-Path $pythonw)) { throw "pythonw.exe가 없습니다: $pythonw" }
    $phone = Test-Phone      # 다시 등록해도 휴대폰 접속 설정은 유지
    foreach ($app in $Apps) {
        $arg = "`"$($app.Script)`"" + $(if ($phone -and $app.Task -eq 'PLC-Dashboard') { ' --lan' })
        $action = New-ScheduledTaskAction -Execute $pythonw -Argument $arg -WorkingDirectory $PSScriptRoot
        # 1분마다 확인해 꺼져 있으면 실행. 로그온 후 첫 실행과 종료 후 재실행을 함께 처리한다
        $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1)
        # 기본값 7은 CPU·디스크 우선순위가 낮아 PC가 바쁠 때 수집이 밀린다. 4는 직접 실행할 때와 같은 보통 우선순위
        $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -Priority 4 -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
        $user = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $app.Task -Action $action -Trigger $trigger -Settings $settings `
            -Principal $user -Description "PLC $($app.Name) 자동 실행 (auto_start.ps1)" -Force | Out-Null
        Write-Host "$($app.Name) 등록: $($app.Task)"
    }
}

function Start-App {
    foreach ($app in $Apps) {
        Enable-ScheduledTask -TaskName $app.Task | Out-Null
        Start-ScheduledTask -TaskName $app.Task
    }
}

function Stop-Task($App) {
    Disable-ScheduledTask -TaskName $App.Task | Out-Null   # 먼저 꺼야 1분 반복으로 다시 켜지지 않는다
    Stop-ScheduledTask -TaskName $App.Task
    # 완전히 끝나기 전에 시작을 요청하면 중복 실행으로 보고 무시된다
    foreach ($i in 1..20) { if (-not (Get-AppProcess $App)) { return }; Start-Sleep -Milliseconds 500 }
    Write-Warning "$($App.Name)가 10초 안에 끝나지 않았습니다."
}

function Stop-App {
    foreach ($app in $Apps) {
        if (-not (Get-AppTask $app)) { continue }
        Stop-Task $app
    }
}

function Show-Status {
    foreach ($app in $Apps) {
        $task = Get-AppTask $app
        $proc = @(Get-AppProcess $app)
        $auto = if (-not $task) { '등록 안 됨' } elseif ($task.State -eq 'Disabled') { '꺼짐' } else { '켜짐' }
        $run = if ($proc.Count) { "동작 중 (PID $($proc.ProcessId -join ', '))" } else { '동작 안 함' }
        Write-Host ("{0}: 자동 실행 {1}, {2}" -f $app.Name, $auto, $run)
    }
    try {
        $conn = (Invoke-RestMethod "$Url/api/state" -TimeoutSec 5).conn
        $text = @{ ok = '정상 수신'; plc_fail = 'PLC 무응답'; stopped = '수집 중단'; nodata = '데이터 없음' }[[string]$conn]
        if (-not $text) { $text = "확인 필요 ($conn)" }
        Write-Host "화면: $Url  $text"
    } catch { Write-Host "화면: $Url  응답 없음" }
    Show-Phone
    $csv = Join-Path $PSScriptRoot ("data\plc_{0:yyyyMMdd}.csv" -f (Get-Date))
    if (Test-Path $csv) { Write-Host "오늘 CSV 마지막 행: $(Get-Content $csv -Tail 1 -Encoding UTF8)" }
    else { Write-Host '오늘 CSV: 없음' }
    $log = Join-Path $PSScriptRoot 'logs\collector.log'
    if (Test-Path $log) { Write-Host '최근 로그:'; Get-Content $log -Tail 5 -Encoding UTF8 | ForEach-Object { Write-Host "  $_" } }
    $hang = Join-Path $PSScriptRoot 'logs\hang.log'
    if ((Test-Path $hang) -and (Get-Item $hang).Length) { Write-Host "멈춤 기록 있음: $hang ($((Get-Item $hang).LastWriteTime))" }
}

switch ($Command) {
    'install' { Stop-App; Install-App; Start-App; Start-Sleep 5; Show-Status }
    'start' { Assert-Installed; Start-App; Start-Sleep 5; Show-Status }
    'stop' { Assert-Installed; Stop-App; Start-Sleep 2; Show-Status }
    'status' { Show-Status }
    'phone-on' { Assert-Installed; Set-Phone $true; Start-Sleep 5; Show-Status }
    'phone-off' { Assert-Installed; Set-Phone $false; Start-Sleep 5; Show-Status }
    'uninstall' {
        Stop-App
        foreach ($app in $Apps) { if (Get-AppTask $app) { Unregister-ScheduledTask -TaskName $app.Task -Confirm:$false } }
        Write-Host '등록을 삭제했습니다. 데이터와 로그는 그대로 있습니다.'
    }
}
