[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ConfirmResourceGroup,
    [string]$StatePath = '.runtime\azure-drill\state.json',
    [switch]$Apply
)
. "$PSScriptRoot\Common.ps1"
$state = Get-Content -Raw $StatePath | ConvertFrom-Json
if (-not $Apply -or $ConfirmResourceGroup -ne $state.resourceGroup) {
    throw 'Deletion requires -Apply and -ConfirmResourceGroup with the exact dedicated resource group name.'
}
Connect-Drill $state
$group = Invoke-Az -Arguments @('group', 'show', '-n', $state.resourceGroup)
if ($group.tags.purpose -ne 'credit-review-drill') { throw 'Refusing to delete an untagged resource group.' }
if ($state.phase -eq 'removed') { throw 'This drill was already removed.' }
foreach ($side in @('a', 'b')) { Stop-RegionalApps $state $side }
$primary = @()
foreach ($side in @('a', 'b')) {
    $dr = Get-DtsState $state.inventory.$side.schedulerId
    if ($dr.properties.replicationRole -eq 'Primary') { $primary += $state.inventory.$side.schedulerId }
}
if ($primary.Count -ne 1) { throw 'Cannot identify one DTS primary. Reconcile pairing before deletion.' }
$uri = "https://management.azure.com$($primary[0])/failoverInstances/default?api-version=$script:DtsVersion"
$null = Invoke-Az -Arguments @('rest', '--method', 'delete', '--uri', $uri)
$null = Invoke-Az -Arguments @('resource', 'wait', '--deleted', '--ids', "$($primary[0])/failoverInstances/default",
    '--api-version', $script:DtsVersion, '--interval', '10', '--timeout', '1800')
foreach ($id in $state.externalRoleAssignmentIds) {
    $null = Invoke-Az -Arguments @('role', 'assignment', 'delete', '--ids', $id)
}
$null = Invoke-Az -Arguments @('group', 'delete', '-n', $state.resourceGroup, '--yes')
$state.phase = 'removed'
Write-JsonFile $state $StatePath
Write-Host 'Dedicated test resources removed. Existing Foundry/Search resources and local evidence were retained.'
