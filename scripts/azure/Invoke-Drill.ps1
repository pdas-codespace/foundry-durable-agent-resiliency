[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Status', 'Isolate', 'Switch', 'Resume', 'Recover', 'Collect')][string]$Action,
    [string]$StatePath = '.runtime\azure-drill\state.json',
    [ValidateSet('a', 'b')][string]$Target = 'b',
    [ValidateSet('Planned', 'Forced')][string]$Mode = 'Planned',
    [string]$EvidenceDirectory = 'evidence\azure-drill',
    [switch]$Apply,
    [switch]$AllowDataLoss,
    [switch]$PrimaryUnavailableAttested,
    [switch]$RegionHealthyAttested
)
. "$PSScriptRoot\Common.ps1"
$state = Get-Content -Raw $StatePath | ConvertFrom-Json
Connect-Drill $state
$group = Invoke-Az -Arguments @('group', 'show', '-n', $state.resourceGroup)
if ($group.tags.purpose -ne 'credit-review-drill') { throw 'Resource group lacks the dedicated drill tag.' }

if ($Action -eq 'Status' -or $Action -eq 'Collect') {
    $inventory = [ordered]@{ activeHint = $state.active; epochHint = $state.epoch; phase = $state.phase }
    $unavailable = @()
    foreach ($side in @('a', 'b')) {
        $inventory[$side] = [ordered]@{}
        foreach ($component in @('dts', 'api', 'worker', 'apiRevisions', 'workerRevisions')) {
            try {
                $inventory[$side][$component] = switch ($component) {
                    'dts' { Get-DtsState $state.inventory.$side.schedulerId }
                    'api' { Invoke-Az -Arguments @('containerapp', 'show', '-g', $state.resourceGroup, '-n', $state.inventory.$side.apiName) }
                    'worker' { Invoke-Az -Arguments @('containerapp', 'show', '-g', $state.resourceGroup, '-n', $state.inventory.$side.workerName) }
                    'apiRevisions' { @(Invoke-Az -Arguments @('containerapp', 'revision', 'list', '-g', $state.resourceGroup, '-n', $state.inventory.$side.apiName)) }
                    'workerRevisions' { @(Invoke-Az -Arguments @('containerapp', 'revision', 'list', '-g', $state.resourceGroup, '-n', $state.inventory.$side.workerName)) }
                }
            } catch {
                Write-Warning "Inventory unavailable: $side/$component : $($_.Exception.Message)"
                $inventory[$side][$component] = @{ error = $_.Exception.Message }
                $unavailable += "$side/$component"
            }
        }
    }
    try { $inventory.cosmos = Invoke-Az -Arguments @('cosmosdb', 'show', '-g', $state.resourceGroup, '-n', $state.inventory.cosmosName) }
    catch {
        Write-Warning "Cosmos inventory unavailable: $($_.Exception.Message)"
        $inventory.cosmos = @{ error = $_.Exception.Message }
        $unavailable += 'cosmos'
    }
    $inventory.unavailableComponents = $unavailable
    Save-DrillEvent $EvidenceDirectory 'inventory' $inventory
    $inventory | ConvertTo-Json -Depth 60
    if ($unavailable.Count) { throw 'Partial inventory saved with explicit errors. Unavailable components are not a pass.' }
    return
}
if (-not $Apply) { throw 'Mutating actions require -Apply. Use Status for a read-only inventory.' }
if ($Action -eq 'Resume') {
    if ($state.phase -ne 'switching' -or $state.pendingTarget -ne $Target) {
        throw 'Resume requires a switching phase and the original pending target.'
    }
    $Mode = $state.pendingMode
} elseif ($state.phase -notin @('ready', 'isolated')) {
    throw "Phase '$($state.phase)' requires manual reconciliation. Collect live inventory; do not blindly retry."
}
if ($Action -eq 'Isolate') {
    if ($Target -ne $state.active) { throw 'Isolate only the active region.' }
    Save-DrillEvent $EvidenceDirectory 'fault-requested' @{ region = $Target; scope = 'Container Apps only; not Azure region/DTS/Cosmos outage' }
    $state.phase = 'isolating'
    Write-JsonFile $state $StatePath
    Stop-RegionalApps $state $Target
    $state.isolated = $Target
    $state.phase = 'isolated'
    Write-JsonFile $state $StatePath
    Save-DrillEvent $EvidenceDirectory 'workload-isolated' @{ region = $Target }
    return
}
if ($Action -eq 'Recover') {
    if (-not $RegionHealthyAttested) { throw 'Confirm regional dependencies and network health with -RegionHealthyAttested.' }
    if ($Target -eq $state.active -or $state.isolated -ne $Target) { throw 'Recover the isolated former primary only.' }
    $dr = Get-DtsState $state.inventory.$Target.schedulerId
    if ($dr.properties.replicationRole -ne 'Secondary' -or $dr.properties.provisioningState -ne 'Succeeded') {
        throw 'Recovered DTS must report Secondary and Succeeded. Leave its apps stopped.'
    }
    # Recovery removes the simulated outage marker; it never restarts stale workers.
    Stop-RegionalApps $state $Target
    $state.isolated = ''
    $state.phase = 'ready'
    Write-JsonFile $state $StatePath
    Save-DrillEvent $EvidenceDirectory 'region-recovered-apps-stopped' @{ region = $Target }
    return
}

Assert-Tokens
if ($Target -eq $state.active -or $state.isolated -eq $Target) { throw 'Target must be a recovered, inactive region.' }
if ($Mode -eq 'Forced' -and (-not $AllowDataLoss -or -not $PrimaryUnavailableAttested)) {
    throw 'Forced promotion requires -AllowDataLoss -PrimaryUnavailableAttested. App isolation alone does not justify it.'
}
$source = $state.active
if ($Action -eq 'Switch') {
    $targetDr = Get-DtsState $state.inventory.$Target.schedulerId
    if ($targetDr.properties.replicationRole -ne 'Secondary' -or $targetDr.properties.provisioningState -ne 'Succeeded') {
        throw 'Target DTS must be a successfully provisioned Secondary.'
    }
    if ($Mode -eq 'Planned') {
        $sourceDr = Get-DtsState $state.inventory.$source.schedulerId
        if ($sourceDr.properties.replicationRole -ne 'Primary') { throw 'Source DTS is not Primary; reconcile live roles.' }
    }
    $state.phase = 'switching'
    # Persist reservation before any change, including failed promotions. Never reuse an issued epoch.
    $state.epoch = [long]$state.epoch + 1
    $state.pendingTarget = $Target
    $state.pendingMode = $Mode
    Write-JsonFile $state $StatePath
    Save-DrillEvent $EvidenceDirectory 'switch-requested' @{ source = $source; target = $Target; epoch = $state.epoch; mode = $Mode }
    Stop-RegionalApps $state $Target
    # In a real outage, source stop can fail. The forced path requires isolation attestation instead.
    if ($Mode -eq 'Planned' -or $state.isolated -eq $source) {
        Stop-RegionalApps $state $source
    } elseif (-not $PrimaryUnavailableAttested) {
        throw 'Source must be isolated before forced promotion.'
    }
    if ($Mode -eq 'Forced') {
        $state.isolated = $source
        Write-JsonFile $state $StatePath
    }
    $operation = if ($Mode -eq 'Planned') { 'failover' } else { 'forceFailoverAllowDataLoss' }
    $uri = "https://management.azure.com$($state.inventory.$Target.schedulerId)/failoverInstances/default/$operation`?api-version=$script:DtsVersion"
    Save-DrillEvent $EvidenceDirectory 'dts-promotion-requested' @{ target = $Target; operation = $operation }
    # Exactly one POST. On any failure, collect state; never automatically repeat a forced promotion.
    $null = Invoke-Az -Arguments @('rest', '--method', 'post', '--uri', $uri)
} else {
    # Resume never issues a promotion. It only continues after live state proves it finished.
    $dr = Get-DtsState $state.inventory.$Target.schedulerId
    if ($dr.properties.replicationRole -ne 'Primary' -or $dr.properties.failoverState -ne 'Succeeded') {
        throw 'Promotion is not complete. Inspect its operation; Resume never repeats the POST.'
    }
    if ($Mode -eq 'Planned') { Stop-RegionalApps $state $source }
}
Wait-Drill -Description 'DTS promotion completion' -Probe {
    $dr = Get-DtsState $state.inventory.$Target.schedulerId
    if ($dr.properties.failoverState -eq 'Failed') { throw 'DTS promotion failed; inspect live roles and contact support.' }
    return ($dr.properties.replicationRole -eq 'Primary' -and $dr.properties.failoverState -eq 'Succeeded')
}
Save-DrillEvent $EvidenceDirectory 'dts-promoted' @{ region = $Target }

$cosmos = Invoke-Az -Arguments @('cosmosdb', 'show', '-g', $state.resourceGroup, '-n', $state.inventory.cosmosName)
$targetLocation = $state.inventory.$Target.location
$sourceLocation = $state.inventory.$source.location
if ($cosmos.writeLocations[0].locationName.Replace(' ', '').ToLower() -ne $targetLocation.Replace(' ', '').ToLower()) {
    if ($Mode -eq 'Forced') {
        throw 'DTS promoted but Cosmos is not writable in target. Wait for Cosmos automatic failover, inspect data/RPO, then use Resume with the SAME target. Do NOT reissue DTS promotion.'
    }
    $policies = @("$targetLocation=0", "$sourceLocation=1")
    foreach ($location in $state.inventory.cosmosLocations) {
        if ($location -notin @($targetLocation, $sourceLocation)) { $policies += "$location=$($policies.Count)" }
    }
    $null = Invoke-Az -Arguments (@('cosmosdb', 'failover-priority-change', '-g', $state.resourceGroup,
        '-n', $state.inventory.cosmosName, '--failover-policies') + $policies)
}
Wait-Drill -Description 'Cosmos target write region' -Probe {
    $db = Invoke-Az -Arguments @('cosmosdb', 'show', '-g', $state.resourceGroup, '-n', $state.inventory.cosmosName)
    return ($db.provisioningState -eq 'Succeeded' -and
        $db.writeLocations[0].locationName.Replace(' ', '').ToLower() -eq $targetLocation.Replace(' ', '').ToLower())
}
Save-DrillEvent $EvidenceDirectory 'cosmos-write-region-confirmed' @{ region = $Target }
Set-RegionalApp $state $Target 'worker' $state.epoch $false
Set-RegionalApp $state $Target 'api' $state.epoch $false
$state.active = $Target
$state.phase = 'awaiting-validation'
Write-JsonFile $state $StatePath
Save-DrillEvent $EvidenceDirectory 'target-started-admission-disabled' @{ region = $Target; epoch = $state.epoch }
Write-Host "Target started with admission DISABLED. Validate the existing run via its regional API:"
Write-Host (Get-ApiBase $state $Target)
Write-Host 'Use Complete-Switch.ps1 only after validating the fence, business progress and dependency telemetry.'
