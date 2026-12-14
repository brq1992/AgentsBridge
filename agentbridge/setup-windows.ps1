param(
    [string]$Install = (Join-Path $env:LOCALAPPDATA 'AgentBridge-M1'),
    [string[]]$SkillTarget,
    [switch]$NoSkill,
    [switch]$AllowAttached
)
# New machine: check the environment, enroll with the invitation code from the Hub administrator,
# start the Agent, install the agentbridge skill and confirm the Hub connection. Run it from a normal
# Start-menu PowerShell (not "Run as administrator", not an AI tool's terminal), inside the extracted
# package; the package folder must stay where it is afterwards:
#   powershell -ExecutionPolicy Bypass -File .\setup-windows.ps1
# Safe to run again: an enrolled machine is not asked for a code, a running Agent is kept.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$bridgePython = Join-Path $PSScriptRoot 'runtime\python.exe'
$bridgeLauncher = Join-Path $PSScriptRoot 'agentbridge.py'
$bridgeState = Join-Path ([IO.Path]::GetFullPath($Install)) 'state'
$bridgeConfig = Join-Path $bridgeState 'network.json'

function Invoke-Bridge([string[]]$Arguments) {
    # The CLI answers {"ok":...} on stdout; an unexpected failure leaves only a traceback on stderr,
    # whose last line becomes the error instead of a wall of Python text.
    $ErrorActionPreference = 'Continue'
    $lines = & $bridgePython $bridgeLauncher --state $bridgeState @Arguments 2>&1
    $out = @($lines | Where-Object { $_ -isnot [Management.Automation.ErrorRecord] }) -join "`n"
    $err = @($lines | Where-Object { $_ -is [Management.Automation.ErrorRecord] } | ForEach-Object { "$_" } | Where-Object { $_.Trim() })
    try { if ($out.Trim()) { return $out | ConvertFrom-Json } } catch { }
    return [pscustomobject]@{ ok = $false; error = $(if ($err) { $err[-1].Trim() } else { 'no output' }) }
}

Write-Host '[1/5] Checking this machine'
$bridgeIdentity = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if ($bridgeIdentity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'This PowerShell runs as administrator. Close it and open a normal PowerShell from the Start menu (an elevated window cannot see mapped drives, and the Agent would run elevated).'
}
if (-not (Test-Path -LiteralPath $bridgePython -PathType Leaf)) { throw 'runtime\python.exe is missing: run this script from the extracted Windows x64 package.' }
$bridgeSiteFile = Join-Path $PSScriptRoot 'site.json'
$bridgeCertificate = Join-Path $PSScriptRoot 'hub-public-cert.pem'
if (-not (Test-Path -LiteralPath $bridgeSiteFile) -or -not (Test-Path -LiteralPath $bridgeCertificate)) {
    throw 'site.json or hub-public-cert.pem is missing: use the internal package from the Hub administrator.'
}
$bridgeSite = Get-Content -Raw -Encoding UTF8 -LiteralPath $bridgeSiteFile | ConvertFrom-Json
& $bridgePython -c 'import sys,ssl,sqlite3,ctypes,websockets,cryptography'
if ($LASTEXITCODE -ne 0) { throw 'The bundled Python runtime failed its check; extract the package again.' }
$bridgeHub = [Uri]($bridgeSite.hub_url -replace '^wss://', 'https://')
$bridgeTcp = New-Object Net.Sockets.TcpClient
try {
    if (-not $bridgeTcp.ConnectAsync($bridgeHub.Host, $bridgeHub.Port).Wait(5000)) { throw 'timeout' }
} catch {
    throw "Cannot reach the Hub at $($bridgeHub.Host):$($bridgeHub.Port). Is its machine on, and is this machine on the office network?"
} finally { $bridgeTcp.Dispose() }
$bridgeRunning = (Test-Path -LiteralPath $bridgeConfig) -and ((Invoke-Bridge @('doctor')).ok -eq $true)
if (-not $bridgeRunning -and -not $AllowAttached) {
    $bridgeProbe = Invoke-Bridge @('agent-start', '--check-breakaway')
    if (-not $bridgeProbe.result.independent_start_possible) {
        throw 'This shell cannot start an independent Agent (it runs inside another program, e.g. an AI tool). Open a normal PowerShell from the Start menu.'
    }
}
Write-Host '      OK'

Write-Host '[2/5] Enrolling with the Hub'
if (Test-Path -LiteralPath $bridgeConfig) {
    Write-Host '      Already enrolled; no invitation code needed.'
} else {
    $bridgeCode = ''
    while (-not $bridgeCode) { $bridgeCode = (Read-Host 'Invitation code from the Hub administrator').Trim() }
    $bridgeEnroll = Invoke-Bridge @('node-enroll', '--url', $bridgeSite.hub_url, '--certificate', $bridgeCertificate,
                                    '--fingerprint', $bridgeSite.hub_fingerprint, '--code', $bridgeCode)
    if (-not $bridgeEnroll.ok) {
        throw "Enrollment rejected. The code may be mistyped, older than one hour or already used, or this machine's IP differs from the one the administrator entered (ipconfig). Ask for a new code. Detail: $($bridgeEnroll.error)"
    }
    Write-Host "      Enrolled as node $($bridgeEnroll.result.node)."
}

Write-Host '[3/5] Starting the Agent'
if ($bridgeRunning) {
    Write-Host '      Already running.'
} else {
    $bridgeStartArgs = @('agent-start', '--hub-config', $bridgeConfig)
    if ($AllowAttached) { $bridgeStartArgs += '--allow-attached' }
    $bridgeStart = Invoke-Bridge $bridgeStartArgs
    if (-not $bridgeStart.ok) { throw "The Agent did not start: $($bridgeStart.error). See Agent.stderr.log in $bridgeState." }
    Write-Host "      PID $($bridgeStart.result.pid) ($($bridgeStart.result.action))"
}

Write-Host '[4/5] Installing the agentbridge skill'
if ($NoSkill) {
    Write-Host '      Skipped (-NoSkill).'
} else {
    if (-not $SkillTarget) {
        # Only tools this user has; Claude when neither folder exists yet.
        $SkillTarget = @('.claude', '.codex') | Where-Object { Test-Path -LiteralPath (Join-Path $HOME $_) } |
            ForEach-Object { Join-Path (Join-Path $HOME $_) 'skills' }
        if (-not $SkillTarget) { $SkillTarget = @(Join-Path $HOME '.claude\skills') }
    }
    $bridgeSkillArgs = @((Join-Path $PSScriptRoot 'tools\install_skill.py'), '--state', $bridgeState)
    foreach ($bridgeTarget in $SkillTarget) { $bridgeSkillArgs += @('--target', $bridgeTarget) }
    $bridgeSkill = (& $bridgePython @bridgeSkillArgs | Out-String) | ConvertFrom-Json
    if (-not $bridgeSkill.ok) { throw 'Skill installation failed.' }
    foreach ($bridgeItem in $bridgeSkill.installed) { Write-Host "      $($bridgeItem.path)" }
}

Write-Host '[5/5] Checking the connection'
$bridgeDeadline = (Get-Date).AddSeconds(30)
do {
    Start-Sleep -Milliseconds 500
    $bridgeHealth = Invoke-Bridge @('doctor')
    if ($bridgeHealth.ok -and $bridgeHealth.result.hub_connected) { break }
} while ((Get-Date) -lt $bridgeDeadline)
if (-not ($bridgeHealth.ok -and $bridgeHealth.result.hub_connected)) {
    throw "The Agent runs but is not connected to the Hub. See Agent.stderr.log in $bridgeState and tell the Hub administrator."
}
Write-Host ''
if ($bridgeHealth.result.windows_job_member) {
    Write-Host "Node $($bridgeHealth.result.node) is connected, but the Agent is tied to the program that ran this"
    Write-Host 'script and stops when it exits. Run the script again later from a normal Start-menu PowerShell.'
} else {
    Write-Host "Done. Node $($bridgeHealth.result.node) is connected to the Hub; you can close this window."
}
Write-Host 'Next: restart Claude Code / Codex, then type /agentbridge in Claude or $agentbridge in Codex.'
Write-Host 'After a reboot, run this script again (no code needed) to start the Agent.'
