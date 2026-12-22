# No Azure calls: command stubs exercise the live-script state machine and safety gates.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repository = Split-Path $PSScriptRoot -Parent
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('credit-drill-test-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $temporary | Out-Null
$originalApi = $env:API_TOKEN
$originalApproval = $env:APPROVAL_TOKEN
$env:API_TOKEN = 'test-api-token-not-a-real-credential'
$env:APPROVAL_TOKEN = 'test-approval-token-not-a-real-credential'
$global:CreditReviewScriptTest = @{
    calls = (New-Object Collections.Generic.List[string])
    primary = 'a'
    writeRegion = 'eastus2'
    failPromotion = $false
    expectedEpoch = 1
    failDtsA = $false
    apps = @{
        'a-api' = $true; 'a-worker' = $true
        'b-api' = $false; 'b-worker' = $false
    }
}

function Assert($Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}

function az {
    $global:LASTEXITCODE = 0
    Assert ($args[0] -is [string] -and $args[0] -notmatch '\s') 'CLI subcommands were collapsed into one argument'
    $command = $args -join ' '
    $appName = if ($command -match '-n ([ab]-(?:api|worker))') { $Matches[1] } else { '' }
    $global:CreditReviewScriptTest.calls.Add($command)
    if ($command -match '^account set') { return }
    if ($command -match '^account show') { return '{"id":"test-subscription","environmentName":"AzureCloud"}' }
    if ($command -match '^group show') { return '{"tags":{"purpose":"credit-review-drill"}}' }
    if ($command -match '^rest --method get') {
        $side = if ($command -match '/schedulers/b/') { 'b' } else { 'a' }
        if ($side -eq 'a' -and $global:CreditReviewScriptTest.failDtsA) { $global:LASTEXITCODE = 1; return }
        $role = if ($global:CreditReviewScriptTest.primary -eq $side) { 'Primary' } else { 'Secondary' }
        return (@{ properties = @{ replicationRole = $role; provisioningState = 'Succeeded'; failoverState = 'Succeeded' } } | ConvertTo-Json)
    }
    if ($command -match '^rest --method post') {
        if ($global:CreditReviewScriptTest.failPromotion) { $global:LASTEXITCODE = 1; return }
        $global:CreditReviewScriptTest.primary = if ($command -match '/schedulers/b/') { 'b' } else { 'a' }
        return '{}'
    }
    if ($command -match '^containerapp revision list') {
        return (ConvertTo-Json -InputObject @(@{
            name = "$appName-revision"; properties = @{ active = $global:CreditReviewScriptTest.apps[$appName] }
        }) -Depth 5)
    }
    if ($command -match '^containerapp replica list') {
        if ($global:CreditReviewScriptTest.apps[$appName]) { return '[{"name":"replica"}]' }
        return '[]'
    }
    if ($command -match '^containerapp revision deactivate') {
        $global:CreditReviewScriptTest.apps[$appName] = $false
        return '{}'
    }
    if ($command -match '^containerapp show') {
        return '{"properties":{"latestRevisionName":"new-revision","configuration":{"ingress":{"fqdn":"test.invalid"}}}}'
    }
    if ($command -match '^containerapp update' -or $command -match '^containerapp revision activate') {
        $global:CreditReviewScriptTest.apps[$appName] = $true
        return '{}'
    }
    if ($command -match '^cosmosdb show') {
        return (@{ provisioningState = 'Succeeded'; writeLocations = @(@{ locationName = $global:CreditReviewScriptTest.writeRegion }) } | ConvertTo-Json -Depth 5)
    }
    if ($command -match '^cosmosdb failover-priority-change') {
        $global:CreditReviewScriptTest.writeRegion = if ($command -match 'centralus=0') { 'centralus' } else { 'eastus2' }
        return '{}'
    }
    throw "Unexpected command: $command"
}

function Invoke-RestMethod {
    param($Uri, $Headers, $TimeoutSec)
    if ($Uri -match '/healthz$') { return @{ region = $global:CreditReviewScriptTest.primary } }
    return @{ runId = 'drill'; ownerRegion = $global:CreditReviewScriptTest.primary; fencingToken = $global:CreditReviewScriptTest.expectedEpoch; dtsStatus = 'RUNNING' }
}

try {
    . (Join-Path $repository 'scripts\azure\Common.ps1')
    $inventory = @{
        cosmosName = 'cosmos'; cosmosLocations = @('eastus2', 'centralus', 'westus3')
        a = @{ location = 'eastus2'; schedulerId = '/schedulers/a'; apiName = 'a-api'; workerName = 'a-worker' }
        b = @{ location = 'centralus'; schedulerId = '/schedulers/b'; apiName = 'b-api'; workerName = 'b-worker' }
    }
    $path = Join-Path $temporary 'state.json'
    $state = @{
        subscriptionId = 'test-subscription'; resourceGroup = 'rg-test'; active = 'a'
        epoch = 1; isolated = ''; phase = 'ready'; inventory = $inventory
        pendingTarget = ''; pendingMode = ''; externalRoleAssignmentIds = @()
    }
    Write-JsonFile $state $path
    $invoke = Join-Path $repository 'scripts\azure\Invoke-Drill.ps1'
    $complete = Join-Path $repository 'scripts\azure\Complete-Switch.ps1'
    $arguments = @{ StatePath = $path; EvidenceDirectory = $temporary }
    $failed = $false
    try { & $invoke -Action Isolate -Target a @arguments } catch { $failed = $true }
    Assert $failed 'Mutation accepted without Apply'
    Assert (-not ($global:CreditReviewScriptTest.calls | Where-Object { $_ -match '^containerapp update|^rest --method post' })) 'Read-only gate mutated Azure'

    & $invoke -Action Isolate -Target a -Apply @arguments
    $saved = Get-Content -Raw $path | ConvertFrom-Json
    Assert ($saved.phase -eq 'isolated' -and $saved.isolated -eq 'a') 'Isolation state not recorded'
    Assert (-not $global:CreditReviewScriptTest.apps['a-api'] -and -not $global:CreditReviewScriptTest.apps['a-worker']) 'A was not isolated'
    & $invoke -Action Switch -Target b -Apply @arguments
    $saved = Get-Content -Raw $path | ConvertFrom-Json
    Assert ($saved.phase -eq 'awaiting-validation' -and $saved.epoch -eq 2) 'B switch did not reserve epoch 2'
    Assert ($global:CreditReviewScriptTest.apps['b-api'] -and $global:CreditReviewScriptTest.apps['b-worker']) 'B apps not started'
    $global:CreditReviewScriptTest.expectedEpoch = 2
    & $complete -RunId drill -Apply -RegionalDependenciesVerified @arguments
    Assert ($global:CreditReviewScriptTest.calls | Where-Object { $_ -match 'failover-priority-change.*centralus=0 eastus2=1 westus3=2' }) 'Cosmos quorum region dropped'
    Assert ($global:CreditReviewScriptTest.calls | Where-Object { $_ -match 'b-api.*ADMIT_RUNS_B=0' }) 'Target API was not staged with admission disabled'

    $failed = $false
    try { & $invoke -Action Switch -Target a -Apply @arguments } catch { $failed = $true }
    Assert $failed 'Failback allowed before recovery'
    & $invoke -Action Recover -Target a -Apply -RegionHealthyAttested @arguments
    & $invoke -Action Switch -Target a -Apply @arguments
    $global:CreditReviewScriptTest.expectedEpoch = 3
    & $complete -RunId drill -Apply -RegionalDependenciesVerified @arguments
    $saved = Get-Content -Raw $path | ConvertFrom-Json
    Assert ($saved.active -eq 'a' -and $saved.epoch -eq 3 -and $saved.phase -eq 'ready') 'Failback did not complete at epoch 3'
    Assert (-not $global:CreditReviewScriptTest.apps['b-api'] -and -not $global:CreditReviewScriptTest.apps['b-worker']) 'B was left running during failback'
    $posts = @($global:CreditReviewScriptTest.calls | Where-Object { $_ -match '^rest --method post' }).Count
    Assert ($posts -eq 2) 'Unexpected promotion count'

    $failed = $false
    try { & $invoke -Action Switch -Target b -Mode Forced -Apply @arguments } catch { $failed = $true }
    Assert $failed 'Forced promotion accepted without data-loss acknowledgement'
    $global:CreditReviewScriptTest.failPromotion = $true
    $failed = $false
    try {
        & $invoke -Action Switch -Target b -Mode Forced -Apply -AllowDataLoss -PrimaryUnavailableAttested @arguments
    } catch { $failed = $true }
    Assert $failed 'Promotion failure not surfaced'
    $saved = Get-Content -Raw $path | ConvertFrom-Json
    Assert ($saved.phase -eq 'switching' -and $saved.epoch -eq 4) 'Failed operation did not persist reserved epoch'
    $global:CreditReviewScriptTest.failPromotion = $false
    $global:CreditReviewScriptTest.primary = 'b'
    $global:CreditReviewScriptTest.writeRegion = 'centralus'
    $posts = @($global:CreditReviewScriptTest.calls | Where-Object { $_ -match '^rest --method post' }).Count
    & $invoke -Action Resume -Target b -Apply -AllowDataLoss -PrimaryUnavailableAttested @arguments
    Assert (@($global:CreditReviewScriptTest.calls | Where-Object { $_ -match '^rest --method post' }).Count -eq $posts) 'Resume repeated promotion'
    $saved = Get-Content -Raw $path | ConvertFrom-Json
    Assert ($saved.epoch -eq 4 -and $saved.phase -eq 'awaiting-validation') 'Resume changed the reserved epoch'
    $global:CreditReviewScriptTest.failDtsA = $true
    $failed = $false
    try { $null = & $invoke -Action Collect @arguments } catch { $failed = $true }
    Assert $failed 'Partial inventory incorrectly reported success'
    $file = Get-ChildItem -Path $temporary -Filter '*-inventory.json' | Sort-Object Name | Select-Object -Last 1
    $partial = Get-Content -Raw $file.FullName | ConvertFrom-Json
    Assert ($partial.details.unavailableComponents -contains 'a/dts') 'Missing inventory error not recorded'
    Assert ($partial.details.b.dts.properties.replicationRole -eq 'Primary') 'B evidence was lost when A was unavailable'

    $config = @{
        subscriptionId = '11111111-1111-1111-1111-111111111111'; resourceGroup = 'rg-lab'; prefix = 'lab123'
        operatorCidr = '192.0.2.1/32'; chatModel = 'chat'; toolVersionEvidence = 'verified versions'
        cosmosWitnessRegion = 'westus3'
        a = @{ location = 'eastus2'; projectEndpoint = 'https://a.services.ai.azure.com/api/projects/test'
            toolboxEndpoint = 'https://a.services.ai.azure.com/api/projects/test/toolboxes/test/mcp'
            projectResourceId = '/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg-a/providers/Microsoft.CognitiveServices/accounts/a/projects/test' }
        b = @{ location = 'centralus'; projectEndpoint = 'https://b.services.ai.azure.com/api/projects/test'
            toolboxEndpoint = 'https://b.services.ai.azure.com/api/projects/test/toolboxes/test/mcp'
            projectResourceId = '/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg-b/providers/Microsoft.CognitiveServices/accounts/b/projects/test' }
    }
    $configPath = Join-Path $temporary 'config.json'
    Write-JsonFile $config $configPath
    $null = Read-DrillConfig $configPath
    $config.operatorCidr = '0.0.0.0/0'
    Write-JsonFile $config $configPath
    $failed = $false
    try { $null = Read-DrillConfig $configPath } catch { $failed = $true }
    Assert $failed 'Broad operator ingress was allowed'
    'Azure script state-machine checks passed (mocked Azure only).'
} finally {
    $env:API_TOKEN = $originalApi
    $env:APPROVAL_TOKEN = $originalApproval
    Remove-Variable -Name CreditReviewScriptTest -Scope Global
    # Delete only this test's known individual artifacts, then its empty directory.
    Get-ChildItem -LiteralPath $temporary -File | ForEach-Object { Remove-Item -LiteralPath $_.FullName }
    Remove-Item -LiteralPath $temporary
}
