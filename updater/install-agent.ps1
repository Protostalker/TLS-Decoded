<#
Install (or remove) the TLS-Decoded update agent on Windows as a Scheduled
Task that starts at logon and restarts itself if it exits.

  Run from an elevated PowerShell in the repo folder:
    .\updater\install-agent.ps1              install / reinstall, start now
    .\updater\install-agent.ps1 -Uninstall   stop and remove
    .\updater\install-agent.ps1 -Status      show task state + last log lines

Why "at logon" and not SYSTEM at boot: Docker Desktop only runs inside a
logged-in user session, so a SYSTEM task would start before Docker exists
and can't reach the user's Docker engine anyway. Set the station PC to log
in automatically (netplwiz) so it comes back by itself after a power cut.

If script execution is blocked, run once:
  Set-ExecutionPolicy -Scope Process Bypass
#>
param(
    [switch]$Uninstall,
    [switch]$Status
)

$ErrorActionPreference = 'Stop'
$TaskName = 'TLS-Decoded Update Agent'
$Repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Agent = Join-Path $Repo 'updater\check_for_updates.py'
$LogFile = Join-Path $Repo 'updater\agent.log'

if ($Status) {
    Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Format-List TaskName, State
    Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue | Format-List LastRunTime, LastTaskResult
    if (Test-Path $LogFile) { Get-Content $LogFile -Tail 30 }
    exit 0
}

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { Write-Error 'Run this from an elevated (Administrator) PowerShell.'; exit 1 }

if ($Uninstall) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed '$TaskName'."
    exit 0
}

# Find a windowless Python 3.8+ (pythonw.exe), preferring the py launcher.
$pythonw = $null
try {
    $exe = (& py -3 -c "import sys; print(sys.executable)" 2>$null)
    if ($exe) { $pythonw = Join-Path (Split-Path $exe) 'pythonw.exe' }
} catch {}
if (-not $pythonw -or -not (Test-Path $pythonw)) {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) { $pythonw = $cmd.Source }
}
if (-not $pythonw -or -not (Test-Path $pythonw)) {
    Write-Error 'pythonw.exe not found. Install Python 3 from python.org (tick "Add to PATH") and re-run.'
    exit 1
}
& (Join-Path (Split-Path $pythonw) 'python.exe') -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)"
if ($LASTEXITCODE -ne 0) { Write-Error 'Python is older than 3.8.'; exit 1 }
foreach ($tool in 'git', 'docker') {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { Write-Error "$tool not found on PATH."; exit 1 }
}

$apiPort = 8000
$envFile = Join-Path $Repo '.env'
if (Test-Path $envFile) {
    $line = Select-String -Path $envFile -Pattern '^API_PORT=' | Select-Object -Last 1
    if ($line) { $apiPort = ($line.Line -split '=', 2)[1].Trim().Trim('"').Trim("'") }
}

$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $pythonw `
    -Argument "`"$Agent`" --daemon --log-file `"$LogFile`"" -WorkingDirectory $Repo
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'TLS-Decoded: applies software updates (see updater/README.md)' | Out-Null

# The agent reads LOCAL_API_URL; only needed when API_PORT isn't 8000.
if ($apiPort -ne 8000 -and $apiPort -ne '8000') {
    [Environment]::SetEnvironmentVariable('LOCAL_API_URL', "http://localhost:$apiPort", 'User')
}

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 3
Write-Host "Installed '$TaskName' for $user (repo $Repo, API port $apiPort)."
Write-Host "Log: $LogFile"
Write-Host "Status: .\updater\install-agent.ps1 -Status"
