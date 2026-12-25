<#
코드, 수집 데이터(파이에서 가져옴), 래더를 OneDrive에 자동 백업 (Windows 작업 스케줄러, 관리자 권한 불필요)

    .\backup.ps1 install     6시간마다 자동 백업 등록(이미 있으면 갱신)
    .\backup.ps1 run         지금 백업
    .\backup.ps1 check       모든 백업 파일이 온전한지 검사
    .\backup.ps1 status      마지막 백업과 자동 실행 상태 확인
    .\backup.ps1 uninstall   자동 백업 등록 삭제 (백업 파일은 유지)
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('install', 'run', 'check', 'status', 'uninstall')]
    [string]$Command
)
$ErrorActionPreference = 'Stop'
$Task = 'PLC-Backup'
$Script = Join-Path $PSScriptRoot 'backup.py'
$WarnHours = 24

function Get-BackupTask { Get-ScheduledTask -TaskPath '\' -TaskName $Task -ErrorAction SilentlyContinue }

function Install-Backup {
    $python = (Get-Command python -ErrorAction Stop).Source
    $pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
    if (-not (Test-Path $pythonw)) { throw "pythonw.exe가 없습니다: $pythonw" }
    $action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$Script`"" -WorkingDirectory $PSScriptRoot
    # 00:10 기준 6시간마다. 자정 직후에 전날 CSV를 끝까지 저장한다. PC가 꺼져 있었으면 켜진 뒤 실행한다
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(10) -RepetitionInterval (New-TimeSpan -Hours 6)
    # 수집을 방해하지 않게 기본값인 낮은 우선순위(7)로 실행한다
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -Priority 7 -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
    $user = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $Task -Action $action -Trigger $trigger -Settings $settings `
        -Principal $user -Description 'PLC 코드, 수집 데이터, 래더 백업 (backup.ps1)' -Force | Out-Null
    Write-Host "자동 백업 등록: $Task"
}

function Show-Status {
    $t = Get-BackupTask
    if (-not $t) { Write-Host '자동 백업: 등록 안 됨' }
    elseif ($t.State -eq 'Disabled') { Write-Host '자동 백업: 꺼짐' }
    else { Write-Host "자동 백업: 켜짐, 다음 실행 $((Get-ScheduledTaskInfo -TaskName $Task).NextRunTime)" }
    $log = Join-Path $PSScriptRoot 'logs\backup.log'
    $lines = @(if (Test-Path "$log.1") { Get-Content "$log.1" -Encoding UTF8 }) + @(if (Test-Path $log) { Get-Content $log -Encoding UTF8 })
    $last = $lines | Where-Object { $_ -match ' INFO 백업 완료' } | Select-Object -Last 1
    if ($last) {
        $at = [datetime]::ParseExact($last.Substring(0, 19), 'yyyy-MM-dd HH:mm:ss', $null)
        Write-Host "마지막 성공: $at"
        if (((Get-Date) - $at).TotalHours -gt $WarnHours) { Write-Warning "${WarnHours}시간 넘게 백업에 성공하지 못했습니다. 아래 로그를 확인하세요." }
    } else { Write-Warning '성공한 백업 기록이 없습니다.' }
    $csv = Get-ChildItem (Join-Path $PSScriptRoot 'data') -Filter 'plc_????????.csv' -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -Last 1
    if ($csv) { Write-Host "가져온 파이 데이터: $($csv.LastWriteTime)까지" }
    if ($env:OneDrive) {
        $dir = Join-Path $env:OneDrive 'plc-collector-backup'
        if (Test-Path $dir) {
            $files = @(Get-ChildItem $dir -Recurse -File)
            Write-Host ("백업 위치: {0} (코드 {1}개, 데이터 {2}개, 래더 {3}개, {4:N1} MB)" -f $dir, @($files | Where-Object Extension -eq '.bundle').Count,
                @($files | Where-Object Extension -eq '.gz').Count, @($files | Where-Object Extension -eq '.xgwx').Count, (($files | Measure-Object Length -Sum).Sum / 1MB))
        } else { Write-Host "백업 위치: $dir (아직 없음)" }
    } else { Write-Warning 'OneDrive 폴더를 찾을 수 없습니다.' }
    if (-not (Get-Process OneDrive -ErrorAction SilentlyContinue)) { Write-Warning 'OneDrive가 실행 중이 아니라 클라우드에 올라가지 않습니다.' }
    if ($lines) { Write-Host '최근 로그:'; $lines | Select-Object -Last 5 | ForEach-Object { Write-Host "  $_" } }
}

switch ($Command) {
    'install' { Install-Backup; Show-Status }
    'run' { & python $Script; exit $LASTEXITCODE }
    'check' { & python $Script --check; exit $LASTEXITCODE }
    'status' { Show-Status }
    'uninstall' {
        if (Get-BackupTask) { Unregister-ScheduledTask -TaskName $Task -Confirm:$false }
        Write-Host '자동 백업 등록을 삭제했습니다. 백업 파일은 그대로 있습니다.'
    }
}
