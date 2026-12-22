[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ConfigPath,
    [string]$StatePath = '.runtime\azure-drill\state.json',
    [string]$Python = 'python',
    [switch]$Apply,
    [switch]$FoundryParityVerified
)
. "$PSScriptRoot\Common.ps1"
$config = Read-DrillConfig $ConfigPath
Assert-Tokens
if (-not $Apply -or -not $FoundryParityVerified) {
    throw 'Deployment incurs charges. Supply -Apply -FoundryParityVerified after completing the Foundry parity checklist.'
}
if (Test-Path $StatePath) { throw 'State already exists. Do not redeploy over an active drill.' }
Connect-Drill $config
foreach ($side in @('a', 'b')) {
    $project = Invoke-Az -Arguments @('resource', 'show', '--ids', $config.$side.projectResourceId)
    if ($project.location.Replace(' ', '').ToLower() -ne $config.$side.location) {
        throw "Foundry project $side is not in the configured region."
    }
}
$exists = Invoke-Az -Arguments @('group', 'exists', '--name', $config.resourceGroup)
if ($exists) { throw 'Use a NEW dedicated resource group. Partial deployments require manual inspection and cleanup before retry.' }
foreach ($provider in @('Microsoft.App', 'Microsoft.OperationalInsights', 'Microsoft.Insights',
    'Microsoft.ManagedIdentity', 'Microsoft.ContainerRegistry', 'Microsoft.DocumentDB', 'Microsoft.Storage', 'Microsoft.DurableTask')) {
    $null = Invoke-Az -Arguments @('provider', 'register', '--namespace', $provider, '--wait')
}
$null = Invoke-Az -Arguments @('group', 'create', '-n', $config.resourceGroup, '-l', $config.a.location,
    '--tags', 'purpose=credit-review-drill')
$deployment = Invoke-Az -Arguments @('deployment', 'group', 'create', '-g', $config.resourceGroup, '-n', 'drill-core',
    '--template-file', (Join-Path $script:Repository 'infra\main.bicep'), '--parameters',
    "prefix=$($config.prefix)", "regionA=$($config.a.location)", "regionB=$($config.b.location)",
    "cosmosWitnessRegion=$($config.cosmosWitnessRegion)")
$inventory = $deployment.properties.outputs.inventory.value
$state = [pscustomobject]@{
    subscriptionId = $config.subscriptionId
    resourceGroup = $config.resourceGroup
    active = 'a'
    epoch = 1
    isolated = ''
    phase = 'provisioning'
    pendingTarget = ''
    pendingMode = ''
    externalRoleAssignmentIds = @()
    inventory = $inventory
}
Write-JsonFile $state $StatePath

$pairUri = "https://management.azure.com$($inventory.a.schedulerId)/failoverInstances/default?api-version=$script:DtsVersion"
$bodyPath = Join-Path (Split-Path (Resolve-Path $StatePath) -Parent) 'pair.json'
Write-JsonFile @{ properties = @{ partnerSchedulerResourceId = $inventory.b.schedulerId } } $bodyPath
$null = Invoke-Az -Arguments @('rest', '--method', 'put', '--uri', $pairUri, '--body', "@$bodyPath")
Wait-Drill -Description 'DTS pairing' -Probe {
    $pair = Get-DtsState $inventory.a.schedulerId
    if ($pair.properties.provisioningState -eq 'Failed') { throw 'DTS pairing failed.' }
    return ($pair.properties.provisioningState -eq 'Succeeded')
}
$secondary = Get-DtsState $inventory.b.schedulerId
if ($secondary.properties.replicationRole -ne 'Secondary') { throw 'B is not the DTS secondary.' }

foreach ($side in @('a', 'b')) {
    $regional = $inventory.$side
    $scheduler = Invoke-Az -Arguments @('resource', 'show', '--ids', $regional.schedulerId, '--api-version', $script:DtsVersion)
    $regional | Add-Member -NotePropertyName dtsEndpoint -NotePropertyValue $scheduler.properties.endpoint
    if (-not $regional.dtsEndpoint) { throw "No DTS endpoint on $side; inspect the scheduler resource before continuing." }
    foreach ($grant in @(
        @{ role = 'AcrPull'; scope = $inventory.registryId },
        @{ role = 'Storage Blob Data Reader'; scope = $regional.storageId },
        @{ role = 'Durable Task Data Contributor'; scope = "$($regional.schedulerId)/taskHubs/$($inventory.taskhub)" },
        @{ role = 'Azure AI User'; scope = $config.$side.projectResourceId }
    )) {
        $assignment = Invoke-Az -Arguments @('role', 'assignment', 'create', '--assignee-object-id', $regional.principalId,
            '--assignee-principal-type', 'ServicePrincipal', '--role', $grant.role, '--scope', $grant.scope)
        if ($grant.role -eq 'Azure AI User') {
            $state.externalRoleAssignmentIds = @($state.externalRoleAssignmentIds) + $assignment.id
            Write-JsonFile $state $StatePath
        }
    }
    $null = Invoke-Az -Arguments @('cosmosdb', 'sql', 'role', 'assignment', 'create', '-g', $config.resourceGroup,
        '--account-name', $inventory.cosmosName, '--principal-id', $regional.principalId,
        '--role-definition-id', "$($inventory.cosmosId)/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002",
        '--scope', "$($inventory.cosmosId)/dbs/creditreview/colls/runs")
}
Write-JsonFile $state $StatePath

$fixtures = Join-Path (Split-Path (Resolve-Path $StatePath) -Parent) 'obligors'
& $Python -m credit_review fixtures $fixtures
if ($LASTEXITCODE -ne 0) { throw 'Fixture generation failed. Run this script from the repository root.' }
# The signed-in deployment identity must also be allowed to upload the fixtures.
$account = Invoke-Az -Arguments @('account', 'show')
$operatorId = if ($account.user.type -eq 'user') {
    (Invoke-Az -Arguments @('ad', 'signed-in-user', 'show')).id
} else {
    (Invoke-Az -Arguments @('ad', 'sp', 'show', '--id', $account.user.name)).id
}
foreach ($side in @('a', 'b')) {
    $null = Invoke-Az -Arguments @('role', 'assignment', 'create', '--assignee-object-id', $operatorId,
        '--role', 'Storage Blob Data Contributor', '--scope', $inventory.$side.storageId)
}
Write-Host 'Waiting 60 seconds for initial RBAC propagation; any later authorization failure is fatal.'
Start-Sleep -Seconds 60
foreach ($side in @('a', 'b')) {
    $null = Invoke-Az -Arguments @('storage', 'blob', 'upload-batch', '--account-name', $inventory.$side.storageName,
        '--auth-mode', 'login', '--destination', 'obligors', '--source', $fixtures, '--overwrite', 'false')
}
$tag = 'drill-' + [DateTime]::UtcNow.ToString('yyyyMMddHHmmss')
$build = Invoke-Az -Arguments @('acr', 'build', '--registry', $inventory.registryName,
    '--image', "credit-review:$tag", '--no-logs', '--no-wait', $script:Repository)
if (-not $build.runId) { throw 'ACR did not return a build run ID.' }
Wait-Drill -Description 'ACR image build' -Probe {
    $run = Invoke-Az -Arguments @('acr', 'task', 'show-run', '--registry', $inventory.registryName, '--run-id', $build.runId)
    if ($run.status -in @('Failed', 'Canceled', 'Error', 'Timeout')) {
        throw "ACR build $($build.runId) failed: $($run.status). Inspect its build logs."
    }
    return ($run.status -eq 'Succeeded')
}
$manifest = Invoke-Az -Arguments @('acr', 'repository', 'show', '--name', $inventory.registryName,
    '--image', "credit-review:$tag")
$image = "$($inventory.registryServer)/credit-review@$($manifest.digest)"
$state | Add-Member -NotePropertyName image -NotePropertyValue $image
Write-JsonFile $state $StatePath

try {
    foreach ($side in @('a', 'b')) {
        $regional = $inventory.$side
        $insights = Invoke-Az -Arguments @('resource', 'show', '--ids', $regional.insightsId, '--api-version', '2020-02-02')
        $values = [ordered]@{
            AZURE_CLIENT_ID = $regional.clientId
            DURABLE_AGENTS_DEPLOYMENT_MODE = 'isolated_v2'
            TASKHUB = $inventory.taskhub
            CHAT_MODEL = $config.chatModel
            STEP_PACING_SECONDS = '60'
            MAX_PARALLEL_OBLIGORS = '3'
            APPROVAL_TIMEOUT_MIN = '120'
            ALLOW_BING_COMPARISON = '0'
            WEB_INTEL_TOOL_NAME = 'web_intel'
            COSMOS_ENDPOINT = $inventory.cosmosEndpoint.TrimEnd('/')
            COSMOS_DATABASE = 'creditreview'
            COSMOS_CONTAINER = 'runs'
        }
        $upper = $side.ToUpper()
        $values["REGION_$upper"] = $regional.location
        $values["DTS_ENDPOINT_$upper"] = $regional.dtsEndpoint.TrimEnd('/')
        $values["FOUNDRY_PROJECT_ENDPOINT_$upper"] = $config.$side.projectEndpoint.TrimEnd('/')
        $values["TOOLBOX_ENDPOINT_$upper"] = $config.$side.toolboxEndpoint
        $values["STORAGE_ENDPOINT_$upper"] = $regional.storageEndpoint.TrimEnd('/')
        $values["FENCING_EPOCH_$upper"] = '1'
        $values["ADMIT_RUNS_$upper"] = if ($side -eq 'a') { '1' } else { '0' }
        $values["APPLICATIONINSIGHTS_CONNECTION_STRING_$upper"] = $insights.properties.ConnectionString
        $variables = @($values.GetEnumerator() | ForEach-Object { @{ name = $_.Key; value = $_.Value } })
        $env:CREDIT_REVIEW_APP_SETTINGS = @{
            location = $regional.location; environmentId = $regional.environmentId
            identityId = $regional.identityId; apiName = $regional.apiName; workerName = $regional.workerName
            registryServer = $inventory.registryServer; image = $image; side = $side
            operatorCidr = $config.operatorCidr; environmentVariables = $variables
        } | ConvertTo-Json -Depth 20 -Compress
        $null = Invoke-Az -Arguments @('deployment', 'group', 'create', '-g', $config.resourceGroup, '-n', "drill-apps-$side",
            '--parameters', (Join-Path $script:Repository 'infra\apps.bicepparam'))
    }
} finally {
    Remove-Item Env:\CREDIT_REVIEW_APP_SETTINGS -ErrorAction SilentlyContinue
}
Stop-RegionalApps $state 'b'
$base = Get-ApiBase $state 'a'
Wait-Drill -Description 'A API health (DTS connectivity and admission)' -TimeoutSeconds 600 -Probe {
    Test-RegionalHealth $base 'a'
}
$state.phase = 'ready'
Write-JsonFile $state $StatePath
Write-Host "Deployment ready. State: $StatePath; A API: $base"
Write-Host 'Complete a baseline run before any fault. API health does not validate models, tools, Blob or Cosmos writes.'
