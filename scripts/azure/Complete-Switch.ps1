[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$RunId,
    [string]$StatePath = '.runtime\azure-drill\state.json',
    [string]$EvidenceDirectory = 'evidence\azure-drill',
    [switch]$Apply,
    [switch]$RegionalDependenciesVerified
)
. "$PSScriptRoot\Common.ps1"
Assert-Tokens
if (-not $Apply -or -not $RegionalDependenciesVerified) { throw 'Requires -Apply -RegionalDependenciesVerified after telemetry review.' }
$state = Get-Content -Raw $StatePath | ConvertFrom-Json
if ($state.phase -ne 'awaiting-validation') { throw 'No completed infrastructure switch awaiting validation.' }
if ($RunId -notmatch '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$') { throw 'Invalid run ID.' }
Connect-Drill $state
$side = $state.active
$base = Get-ApiBase $state $side
$doc = Invoke-RestMethod "$base/runs/$RunId" -Headers @{ Authorization = "Bearer $env:API_TOKEN" } -TimeoutSec 30
if ($doc.runId -ne $RunId -or $doc.ownerRegion -ne $side -or [long]$doc.fencingToken -ne [long]$state.epoch) {
    throw 'Existing run has not acquired the target fence. Do not open admission.'
}
if ($doc.dtsStatus -in @('FAILED', 'TERMINATED', 'SUSPENDED') -or -not $doc.dtsStatus) {
    throw "Run scheduler status is not healthy: $($doc.dtsStatus)"
}
$dr = Get-DtsState $state.inventory.$side.schedulerId
if ($dr.properties.replicationRole -ne 'Primary' -or $dr.properties.failoverState -ne 'Succeeded') {
    throw 'Target DTS is not confirmed Primary/Succeeded.'
}
$cosmos = Invoke-Az -Arguments @('cosmosdb', 'show', '-g', $state.resourceGroup, '-n', $state.inventory.cosmosName)
if ($cosmos.provisioningState -ne 'Succeeded' -or
    $cosmos.writeLocations[0].locationName.Replace(' ', '').ToLower() -ne $state.inventory.$side.location) {
    throw 'Cosmos target write authority is not confirmed.'
}
Set-RegionalApp $state $side 'api' $state.epoch $true
Wait-Drill -Description 'admitted API health' -TimeoutSeconds 600 -Probe {
    Test-RegionalHealth $base $side
}
$state.phase = if ($state.isolated) { 'isolated' } else { 'ready' }
$state.pendingTarget = ''
$state.pendingMode = ''
Write-JsonFile $state $StatePath
Save-DrillEvent $EvidenceDirectory 'admission-enabled' @{ region = $side; epoch = $state.epoch; runId = $RunId; base = $base }
Write-Host "Active API: $base"
