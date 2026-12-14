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
# It shows this machine's IP for the administrator before asking for the code, so it can be started
# first and left waiting. Safe to run again: an enrolled machine is not asked for a code, a running
# Agent is kept, and after a reboot it just starts the Agent (even while the Hub is unreachable).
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
$bridgeEnrolled = Test-Path -LiteralPath $bridgeConfig
# The Hub sees the address this connection comes from; that, not any other ipconfig entry
# (VPN, Hyper-V, WSL), is the IP the administrator must enter.
$bridgeHub = [Uri]($bridgeSite.hub_url -replace '^wss://', 'https://')
$bridgeLocalIp = $null
$bridgeTcp = New-Object Net.Sockets.TcpClient
try {
    if ($bridgeTcp.ConnectAsync($bridgeHub.Host, $bridgeHub.Port).Wait(5000)) { $bridgeLocalIp = $bridgeTcp.Client.LocalEndPoint.Address.ToString() }
} catch { } finally { $bridgeTcp.Dispose() }
if (-not $bridgeLocalIp) {
    $bridgeUnreachable = "Cannot reach the Hub at $($bridgeHub.Host):$($bridgeHub.Port). Is its machine on, and is this machine on the office network?"
    if (-not $bridgeEnrolled) { throw $bridgeUnreachable }
    Write-Warning "$bridgeUnreachable The Agent is started anyway and connects once the Hub is back."
}
$bridgeRunning = $bridgeEnrolled -and ((Invoke-Bridge @('doctor')).ok -eq $true)
if (-not $bridgeRunning -and -not $AllowAttached) {
    $bridgeProbe = Invoke-Bridge @('agent-start', '--check-breakaway')
    if (-not $bridgeProbe.ok) { throw "Could not check how the Agent would be started: $($bridgeProbe.error)" }
    if (-not $bridgeProbe.result.independent_start_possible) {
        throw 'This shell cannot start an independent Agent (it runs inside another program, e.g. an AI tool). Open a normal PowerShell from the Start menu.'
    }
}
Write-Host '      OK'

Write-Host '[2/5] Enrolling with the Hub'
if ($bridgeEnrolled) {
    Write-Host '      Already enrolled; no invitation code needed.'
} else {
    Write-Host "      This machine's IP as the Hub sees it: $bridgeLocalIp"
    Write-Host '      Give this IP to the Hub administrator, who then gives you an invitation code.'
    $bridgeCode = ''
    while (-not $bridgeCode) { $bridgeCode = (Read-Host 'Invitation code from the Hub administrator').Trim() }
    $bridgeEnroll = Invoke-Bridge @('node-enroll', '--url', $bridgeSite.hub_url, '--certificate', $bridgeCertificate,
                                    '--fingerprint', $bridgeSite.hub_fingerprint, '--code', $bridgeCode)
    if (-not $bridgeEnroll.ok) {
        throw ("Enrollment rejected. The code may be mistyped, older than one hour or already used, or the administrator " +
               "entered an IP other than $bridgeLocalIp. Ask for a new code and run this script again. If the administrator " +
               "is told the node name is already enrolled (the connection dropped during enrollment), a new node name is " +
               "needed. Detail: $($bridgeEnroll.error)")
    }
    Write-Host "      Enrolled as node $($bridgeEnroll.result.node)."
}

Write-Host '[3/5] Starting the Agent'
$bridgeAttached = $false
if ($bridgeRunning) {
    Write-Host '      Already running.'
} else {
    $bridgeStartArgs = @('agent-start', '--hub-config', $bridgeConfig)
    if ($AllowAttached) { $bridgeStartArgs += '--allow-attached' }
    $bridgeStart = Invoke-Bridge $bridgeStartArgs
    if (-not $bridgeStart.ok) { throw "The Agent did not start: $($bridgeStart.error). See Agent.stderr.log in $bridgeState." }
    # Only a refused breakaway (accepted with -AllowAttached) ties the Agent to this program's
    # lifetime; Windows job membership alone does not.
    $bridgeAttached = $bridgeStart.result.breakaway -eq $false
    Write-Host "      PID $($bridgeStart.result.pid) ($($bridgeStart.result.action))"
}

Write-Host '[4/5] Installing the agentbridge skill'
if ($NoSkill) {
    Write-Host '      Skipped (-NoSkill).'
} else {
    if (-not $SkillTarget) {
        # Only tools this user has; Claude when neither is there yet.
        $bridgeHomes = @()
        if (Test-Path -LiteralPath (Join-Path $HOME '.claude')) { $bridgeHomes += Join-Path $HOME '.claude' }
        $bridgeCodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
        if (Test-Path -LiteralPath $bridgeCodexHome) { $bridgeHomes += $bridgeCodexHome }
        if (-not $bridgeHomes) { $bridgeHomes = @(Join-Path $HOME '.claude') }
        $SkillTarget = $bridgeHomes | ForEach-Object { Join-Path $_ 'skills' }
    }
    $bridgeSkillArgs = @((Join-Path $PSScriptRoot 'tools\install_skill.py'), '--state', $bridgeState)
    foreach ($bridgeTarget in $SkillTarget) { $bridgeSkillArgs += @('--target', $bridgeTarget) }
    $bridgeSkill = (& $bridgePython @bridgeSkillArgs | Out-String) | ConvertFrom-Json
    if (-not $bridgeSkill.ok) { throw 'Skill installation failed.' }
    foreach ($bridgeItem in $bridgeSkill.installed) { Write-Host "      $($bridgeItem.path)" }
}

Write-Host '[5/5] Checking the connection'
$bridgeDeadline = (Get-Date).AddSeconds($(if ($bridgeLocalIp) { 30 } else { 5 }))
do {
    Start-Sleep -Milliseconds 500
    $bridgeHealth = Invoke-Bridge @('doctor')
    if ($bridgeHealth.ok -and $bridgeHealth.result.hub_connected) { break }
} while ((Get-Date) -lt $bridgeDeadline)
Write-Host ''
if (-not ($bridgeHealth.ok -and $bridgeHealth.result.hub_connected)) {
    if (-not $bridgeLocalIp -and $bridgeHealth.ok) {
        Write-Host 'The Agent runs but the Hub is unreachable right now; it connects by itself once the Hub is back.'
        Write-Host 'You can close this window.'
        return
    }
    throw "The Agent is not connected to the Hub. See Agent.stderr.log in $bridgeState and tell the Hub administrator."
}
if ($bridgeAttached) {
    Write-Host "Node $($bridgeHealth.result.node) is connected, but the Agent is tied to the program that ran this"
    Write-Host 'script and stops when it exits. Later run "agentbridge.py --state <state> stop", then this script again from'
    Write-Host 'a normal Start-menu PowerShell.'
} else {
    Write-Host "Done. Node $($bridgeHealth.result.node) is connected to the Hub; you can close this window."
}
Write-Host 'Next: restart Claude Code / Codex, then type /agentbridge in Claude or $agentbridge in Codex, and run doctor'
Write-Host 'once to check that conversation shows "ready" under endpoint_health.'
Write-Host 'After a reboot, run this script again (no code needed) to start the Agent.'
