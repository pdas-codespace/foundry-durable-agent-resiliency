# No Azure calls: check bootstrap ordering and regional environment construction.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repository = Split-Path $PSScriptRoot -Parent
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('credit-deploy-test-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $temporary | Out-Null
$originalApi = $env:API_TOKEN
$originalApproval = $env:APPROVAL_TOKEN
$env:API_TOKEN = 'fake-api-token-for-deployment-test'
$env:APPROVAL_TOKEN = 'fake-approval-token-for-deployment-test'
$global:CreditReviewDeploymentTest = @{
    calls = (New-Object Collections.Generic.List[string])
    apps = @{}
}

function az {
    $global:LASTEXITCODE = 0
    if ($args[0] -match '\s') { throw 'CLI argument array collapsed' }
    if ($args -contains $env:API_TOKEN -or $args -contains $env:APPROVAL_TOKEN) { throw 'Token passed as CLI argument' }
    $command = $args -join ' '
    $global:CreditReviewDeploymentTest.calls.Add($command)
    if ($command -match '^account set') { return }
    if ($command -match '^account show') {
        return '{"id":"11111111-1111-1111-1111-111111111111","environmentName":"AzureCloud","user":{"type":"user"}}'
    }
    if ($command -match '^ad signed-in-user show') { return '{"id":"operator-object"}' }
    if ($command -match '^group exists') { return 'false' }
    if ($command -match '^provider register|^group create') { return '{}' }
    if ($command -match '^resource show') {
        if ($command -match '/projects/') {
            $location = if ($command -match '/accounts/a/') { 'eastus2' } else { 'centralus' }
            return (@{ location = $location } | ConvertTo-Json)
        }
        if ($command -match '/schedulers/([ab])') {
            return (@{ properties = @{ endpoint = "https://$($Matches[1]).dts.example.test" } } | ConvertTo-Json)
        }
        if ($command -match '/components/') { return '{"properties":{"ConnectionString":"InstrumentationKey=fake"}}' }
    }
    if ($command -match '^deployment group create.*-n drill-core') {
        $inventory = @{
            taskhub = 'creditreview'; registryId = '/registries/test'; registryName = 'registry'
            registryServer = 'registry.azurecr.io'; cosmosId = '/cosmos/test'; cosmosName = 'cosmos'
            cosmosEndpoint = 'https://cosmos.example.test/'; cosmosLocations = @('eastus2', 'centralus', 'westus3')
        }
        foreach ($side in @('a', 'b')) {
            $inventory[$side] = @{
                location = $(if ($side -eq 'a') { 'eastus2' } else { 'centralus' })
                schedulerId = "/schedulers/$side"; identityId = "/identities/$side"
                clientId = "client-$side"; principalId = "principal-$side"; storageId = "/storage/$side"
                storageName = "storage$side"; storageEndpoint = "https://storage$side.blob.core.windows.net/"
                insightsId = "/components/$side"; environmentId = "/environments/$side"
                apiName = "$side-api"; workerName = "$side-worker"; workspaceId = "workspace-$side"
            }
        }
        return (@{ properties = @{ outputs = @{ inventory = @{ value = $inventory } } } } | ConvertTo-Json -Depth 20)
    }
    if ($command -match '^deployment group create.*-n drill-apps-([ab])') {
        $global:CreditReviewDeploymentTest.apps[$Matches[1]] = $env:CREDIT_REVIEW_APP_SETTINGS | ConvertFrom-Json
        return '{}'
    }
    if ($command -match '^rest --method put') { return '{}' }
    if ($command -match '^rest --method get') {
        $role = if ($command -match '/schedulers/a/') { 'Primary' } else { 'Secondary' }
        return (@{ properties = @{ provisioningState = 'Succeeded'; replicationRole = $role } } | ConvertTo-Json)
    }
    if ($command -match '^role assignment create') {
        return (@{ id = "/roleAssignments/$([guid]::NewGuid())" } | ConvertTo-Json)
    }
    if ($command -match '^cosmosdb sql role assignment create|^storage blob upload-batch') { return '{}' }
    if ($command -match '^acr build') {
        if ($args -notcontains '--no-logs' -or $args -notcontains '--no-wait') { throw 'Build must return JSON and be polled' }
        return '{"runId":"build-1"}'
    }
    if ($command -match '^acr task show-run') { return '{"status":"Succeeded"}' }
    if ($command -match '^acr repository show') { return '{"digest":"sha256:0123456789abcdef"}' }
    if ($command -match '^containerapp revision list') { return '[]' }
    if ($command -match '^containerapp show') { return '{"properties":{"configuration":{"ingress":{"fqdn":"test.invalid"}}}}' }
    throw "Unexpected command: $command"
}

function Start-Sleep { param($Seconds) }
function Invoke-RestMethod { param($Uri, $TimeoutSec); return @{ region = 'a' } }
function Mock-DrillPython {
    if (($args -join ' ') -notmatch '^-m credit_review fixtures ') { throw 'Unexpected Python command' }
    $global:LASTEXITCODE = 0
}

try {
    . (Join-Path $repository 'scripts\azure\Common.ps1')
    $config = @{
        subscriptionId = '11111111-1111-1111-1111-111111111111'; resourceGroup = 'rg-lab'; prefix = 'lab123'
        operatorCidr = '192.0.2.1/32'; chatModel = 'chat'; toolVersionEvidence = 'verified versions'
        cosmosWitnessRegion = 'westus3'
    }
    foreach ($side in @('a', 'b')) {
        $config[$side] = @{
            location = $(if ($side -eq 'a') { 'eastus2' } else { 'centralus' })
            projectEndpoint = "https://$side.services.ai.azure.com/api/projects/test"
            toolboxEndpoint = "https://$side.services.ai.azure.com/api/projects/test/toolboxes/test/mcp"
            projectResourceId = "/subscriptions/$($config.subscriptionId)/resourceGroups/rg-$side/providers/Microsoft.CognitiveServices/accounts/$side/projects/test"
        }
    }
    $configPath = Join-Path $temporary 'config.json'
    $statePath = Join-Path $temporary 'state.json'
    Write-JsonFile $config $configPath
    & (Join-Path $repository 'scripts\azure\Deploy-Drill.ps1') -ConfigPath $configPath -StatePath $statePath `
        -Python Mock-DrillPython -Apply -FoundryParityVerified
    $state = Get-Content -Raw $statePath | ConvertFrom-Json
    if ($state.phase -ne 'ready' -or $state.externalRoleAssignmentIds.Count -ne 2) {
        throw 'Bootstrap state or external grants not persisted'
    }
    foreach ($side in @('a', 'b')) {
        $app = $global:CreditReviewDeploymentTest.apps[$side]
        $values = @{}
        foreach ($entry in $app.environmentVariables) { $values[$entry.name] = $entry.value }
        $upper = $side.ToUpper()
        if ($app.image -ne 'registry.azurecr.io/credit-review@sha256:0123456789abcdef' -or
            $values.AZURE_CLIENT_ID -ne "client-$side" -or
            $values["DTS_ENDPOINT_$upper"] -ne "https://$side.dts.example.test" -or
            $values["FOUNDRY_PROJECT_ENDPOINT_$upper"] -ne $config[$side].projectEndpoint -or
            $values["STORAGE_ENDPOINT_$upper"] -ne "https://storage$side.blob.core.windows.net") {
            throw "Wrong regional deployment environment: $side"
        }
        $expectedAdmission = if ($side -eq 'a') { '1' } else { '0' }
        if ($values["ADMIT_RUNS_$upper"] -ne $expectedAdmission) { throw 'Wrong initial admission' }
    }
    $calls = $global:CreditReviewDeploymentTest.calls
    $pair = @($calls | Where-Object { $_ -match '^rest --method put' })[0]
    if ($calls.IndexOf($pair) -gt $calls.IndexOf(@($calls | Where-Object { $_ -match 'drill-apps-a' })[0])) {
        throw 'Workers deployed before scheduler pairing'
    }
    'Azure deployment construction checks passed (mocked Azure only).'
} finally {
    $env:API_TOKEN = $originalApi
    $env:APPROVAL_TOKEN = $originalApproval
    Remove-Variable -Name CreditReviewDeploymentTest -Scope Global
    Get-ChildItem -LiteralPath $temporary -File | ForEach-Object { Remove-Item -LiteralPath $_.FullName }
    Remove-Item -LiteralPath $temporary
}
