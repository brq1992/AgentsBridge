param(
    [string]$State = $env:AGENTBRIDGE_HUB_STATE,
    [string]$RemoteIp,
    [string]$Label,
    [string]$Project = 'agentbridge-m0',
    [string]$HubUrl,
    [string]$Python
)
# Hub administrator, on the Hub machine: create (or reuse) a node for a new machine and print a
# one-time invitation code for it. Asks for the new machine's IPv4 and a node name. Starts nothing;
# the running Hub keeps running. The code is valid for one hour, once, from that IP only.
#   powershell -ExecutionPolicy Bypass -File .\invite-node.ps1 -State <Hub state directory>
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
if (-not $Python) { $Python = Join-Path $PSScriptRoot 'runtime\python.exe' }
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw "Python not found: $Python. Pass -Python." }
$bridgeLauncher = Join-Path $PSScriptRoot 'agentbridge.py'
if (-not $State) { $State = (Read-Host 'Hub state directory (the folder with hub.json)').Trim().Trim('"') }
$State = [IO.Path]::GetFullPath($State)
if (-not (Test-Path -LiteralPath (Join-Path $State 'hub.json'))) { throw "Not a Hub state directory (no hub.json): $State" }
if (-not $HubUrl) {
    $bridgeSite = Join-Path $PSScriptRoot 'site.json'
    if (Test-Path -LiteralPath $bridgeSite) { $HubUrl = (Get-Content -Raw -Encoding UTF8 -LiteralPath $bridgeSite | ConvertFrom-Json).hub_url }
}
if (-not $HubUrl) { $HubUrl = (Read-Host 'Hub URL (wss://host:port)').Trim() }
if (-not $HubUrl.StartsWith('wss://')) { throw 'Hub URL must start with wss://' }

function Invoke-Hub([string[]]$Arguments) {
    # The CLI prints {"ok":true,"result":...} or {"ok":false,"error":...} on stdout.
    $raw = & $Python $bridgeLauncher --state $State @Arguments
    try { $data = ($raw | Out-String) | ConvertFrom-Json } catch { throw "Unexpected output from $($Arguments[0]): $raw" }
    if (-not $data.ok) { throw "$($Arguments[0]) failed: $($data.error)" }
    return $data.result
}
function Test-IPv4([string]$Text) {
    $parsed = $null
    return ($Text -match '^\d{1,3}(\.\d{1,3}){3}$') -and [Net.IPAddress]::TryParse($Text, [ref]$parsed)
}

while (-not (Test-IPv4 $RemoteIp)) {
    if ($RemoteIp) { Write-Host "Not an IPv4 address: $RemoteIp" }
    $RemoteIp = (Read-Host "New machine's IPv4 (from ipconfig on that machine)").Trim()
}
$bridgeDefault = 'win-' + $RemoteIp.Split('.')[-1]
while (-not $Label -or $Label -cnotmatch '^[a-z0-9][a-z0-9_-]{0,47}$') {
    if ($Label) { Write-Host 'Node names use lowercase letters, digits, - and _ only.' }
    $Label = (Read-Host "Node name [$bridgeDefault]").Trim()
    if (-not $Label) { $Label = $bridgeDefault }
}

$bridgeNode = @((Invoke-Hub @('hub-status')).nodes | Where-Object { $_.label -eq $Label })
if ($bridgeNode.Count -gt 0) {
    $bridgeNode = $bridgeNode[0]
    if ([int]$bridgeNode.revoked) { throw "Node $Label was revoked; choose another name." }
    if ($bridgeNode.machine_id) { throw "Node $Label is already enrolled on a machine; choose another name (or revoke it first)." }
    $bridgeNodeId = $bridgeNode.id
    Write-Host "Reusing node $Label (created earlier, never enrolled)."
} else {
    $bridgeNodeId = (Invoke-Hub @('hub-node-add', '--label', $Label, '--project', $Project, '--url', $HubUrl)).node_id
    Write-Host "Created node $Label."
}
$bridgeInvite = Invoke-Hub @('hub-invite', '--node', $bridgeNodeId, '--remote-ip', $RemoteIp)
$bridgeCode = (Get-Content -Raw -Encoding UTF8 -LiteralPath $bridgeInvite.invitation_file | ConvertFrom-Json).code
Write-Host ''
Write-Host "Node: $Label    Machine IP: $RemoteIp    Valid: 60 minutes, one use, from that IP only"
Write-Host "Invitation code: $bridgeCode"
Write-Host ''
Write-Host 'Give the code privately to the person at that machine. They run setup-windows.ps1 from the'
Write-Host 'package and paste it when asked. It must never be pasted into an AI conversation.'
Write-Host "Their address will be $Label/<alias>, e.g. $Label/claude."
