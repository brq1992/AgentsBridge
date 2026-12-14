param(
    [string]$State = $env:AGENTBRIDGE_HUB_STATE,
    [string]$RemoteIp,
    [string]$Label,
    [string]$Project,
    [string]$HubUrl,
    [string]$Python
)
# Hub administrator, on the Hub machine: create (or reuse) a node for a new machine and issue a
# one-time invitation code for it. Asks for the new machine's IPv4 and a node name. It writes the
# node and the invitation to the Hub database; the running Hub keeps running and needs no restart.
# The code is valid for one hour, once, from that IP only. Run it in a PowerShell window you are
# looking at: when the output is captured (an AI tool's terminal, a pipe, a log), the code is not
# printed and the script names the private file that holds it instead.
#   powershell -ExecutionPolicy Bypass -File .\invite-node.ps1 -State <Hub state directory>
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
if (-not $Python) { $Python = Join-Path $PSScriptRoot 'runtime\python.exe' }
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw "Python not found: $Python. Pass -Python." }
$bridgeLauncher = Join-Path $PSScriptRoot 'agentbridge.py'
if (-not $State) { $State = (Read-Host 'Hub state directory (the folder with hub.json)').Trim().Trim('"') }
$State = [IO.Path]::GetFullPath($State)
if (-not (Test-Path -LiteralPath (Join-Path $State 'hub.json'))) { throw "Not a Hub state directory (no hub.json): $State" }
$bridgeSite = $null
$bridgeSiteFile = Join-Path $PSScriptRoot 'site.json'
if (Test-Path -LiteralPath $bridgeSiteFile) { $bridgeSite = Get-Content -Raw -Encoding UTF8 -LiteralPath $bridgeSiteFile | ConvertFrom-Json }
if (-not $HubUrl -and $bridgeSite) { $HubUrl = $bridgeSite.hub_url }
if (-not $HubUrl) { $HubUrl = (Read-Host 'Hub URL (wss://host:port)').Trim() }
if (-not $HubUrl.StartsWith('wss://')) { throw 'Hub URL must start with wss://' }
# Same default as bind-self (site.json "project", else agentbridge-m0): nodes and sessions must agree.
if (-not $Project -and $bridgeSite -and $bridgeSite.project) { $Project = $bridgeSite.project }
if (-not $Project) { $Project = 'agentbridge-m0' }

function Invoke-Hub([string[]]$Arguments) {
    # The CLI prints {"ok":true,"result":...} or {"ok":false,"error":...} on stdout.
    $raw = & $Python $bridgeLauncher --state $State @Arguments
    try { $data = ($raw | Out-String) | ConvertFrom-Json } catch { $data = $null }
    if (-not $data) { throw "$($Arguments[0]) failed without an answer (is the Hub database locked? see the error above)" }
    if (-not $data.ok) { throw "$($Arguments[0]) failed: $($data.error)" }
    return $data.result
}
function Test-IPv4([string]$Text) {
    # Dotted quad written canonically: .NET would also accept '010.1.1.1' (as 8.1.1.1), which the Hub refuses.
    $parsed = $null
    if ($Text -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { return $false }
    if (-not [Net.IPAddress]::TryParse($Text, [ref]$parsed)) { return $false }
    return $parsed.ToString() -eq $Text
}

while (-not (Test-IPv4 $RemoteIp)) {
    if ($RemoteIp) { Write-Host "Not an IPv4 address in the usual form (no leading zeros): $RemoteIp" }
    $RemoteIp = (Read-Host "New machine's IPv4 (setup-windows.ps1 shows it, or ipconfig on that machine)").Trim()
}
$bridgeNodes = @((Invoke-Hub @('hub-status')).nodes)
$bridgeTaken = @($bridgeNodes | Where-Object { $_.machine_id -or [int]$_.revoked } | ForEach-Object { $_.label })
function Get-FreeLabel([string]$Base) {
    if ($bridgeTaken -notcontains $Base) { return $Base }
    $n = 2
    while ($bridgeTaken -contains "$Base-$n") { $n++ }
    return "$Base-$n"
}
$bridgeDefault = Get-FreeLabel ('win-' + $RemoteIp.Split('.')[-1])
while ($true) {
    while (-not $Label -or $Label -cnotmatch '^[a-z0-9][a-z0-9_-]{0,47}$') {
        if ($Label) { Write-Host 'Node names use lowercase letters, digits, - and _ only.' }
        $Label = (Read-Host "Node name [$bridgeDefault]").Trim()
        if (-not $Label) { $Label = $bridgeDefault }
    }
    if ($bridgeTaken -notcontains $Label) { break }
    # Enrolled or revoked names cannot be invited again. An enrollment whose answer was lost
    # (network dropped) also leaves the name enrolled: the new machine simply uses a new name.
    $bridgeSuggestion = Get-FreeLabel $Label
    $bridgeMessage = "Node $Label is already enrolled or revoked and cannot be invited again; use a new name such as $bridgeSuggestion."
    if ($PSBoundParameters.ContainsKey('Label')) { throw $bridgeMessage }
    Write-Host $bridgeMessage
    $bridgeDefault = $bridgeSuggestion
    $Label = $null
}

$bridgeNode = @($bridgeNodes | Where-Object { $_.label -eq $Label })
if ($bridgeNode.Count -gt 0) {
    $bridgeNodeId = $bridgeNode[0].id
    Write-Host "Reusing node $Label (created earlier, never enrolled)."
} else {
    $bridgeNodeId = (Invoke-Hub @('hub-node-add', '--label', $Label, '--project', $Project, '--url', $HubUrl)).node_id
    Write-Host "Created node $Label (project $Project)."
}
$bridgeInvite = Invoke-Hub @('hub-invite', '--node', $bridgeNodeId, '--remote-ip', $RemoteIp)
Write-Host ''
Write-Host "Node: $Label    Machine IP: $RemoteIp    Valid: 60 minutes, one use, from that IP only"
if ([Console]::IsOutputRedirected -or -not [Environment]::UserInteractive) {
    # Captured output (an AI tool, a pipe, a log) must not carry the code.
    Write-Host 'Output is captured, so the code is not shown here. Open this private file yourself to read it:'
    Write-Host "  $($bridgeInvite.invitation_file)"
} else {
    $bridgeCode = (Get-Content -Raw -Encoding UTF8 -LiteralPath $bridgeInvite.invitation_file | ConvertFrom-Json).code
    Write-Host "Invitation code: $bridgeCode"
}
Write-Host ''
Write-Host 'Give the code privately to the person at that machine; setup-windows.ps1 asks for it.'
Write-Host 'It must never be pasted into an AI conversation.'
Write-Host "Their address will be $Label/<alias>, e.g. $Label/claude."
