Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$script:Repository = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$script:DtsVersion = '2026-07-01-preview'

function Invoke-Az {
    param([Parameter(Mandatory)][string[]]$Arguments)
    # Do not echo arguments: deployments can contain secret parameter-file paths.
    $result = & az @Arguments --only-show-errors --output json
    if ($LASTEXITCODE -ne 0) { throw "Azure CLI failed: $($Arguments[0]). Inspect the preceding error." }
    if ($result) { return (($result -join "`n") | ConvertFrom-Json) }
}

function Write-JsonFile {
    param($Value, [string]$Path)
    $Path = [IO.Path]::GetFullPath($Path)
    $parent = Split-Path $Path -Parent
    if ($parent -and -not (Test-Path $parent)) { New-Item -ItemType Directory -Path $parent | Out-Null }
    $json = $Value | ConvertTo-Json -Depth 60
    $temporary = "$Path.$([guid]::NewGuid().ToString('N')).tmp"
    try {
        [IO.File]::WriteAllText($temporary, $json, (New-Object Text.UTF8Encoding($false)))
        if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temporary, $Path, [NullString]::Value) }
        else { [IO.File]::Move($temporary, $Path) }
    } finally {
        if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
    }
}

function Read-DrillConfig {
    param([string]$Path)
    $config = Get-Content -Raw $Path | ConvertFrom-Json
    if ($config.subscriptionId -notmatch '^[0-9a-fA-F-]{36}$' -or
        $config.prefix -notmatch '^[a-z][a-z0-9]{2,7}$' -or
        $config.resourceGroup -notmatch '^rg-[A-Za-z0-9-]+$') {
        throw 'Use a subscription UUID, a 3-8 lowercase alphanumeric prefix, and a dedicated rg-* resource group.'
    }
    $text = $config | ConvertTo-Json -Depth 10
    if ($text -match 'REPLACE|00000000-0000|203\.0\.113\.') { throw 'Replace every example placeholder first.' }
    if ($config.a.location -eq $config.b.location) { throw 'Choose distinct Azure regions.' }
    if (-not $config.chatModel -or -not $config.toolVersionEvidence) { throw 'Record the model deployment and toolbox parity evidence.' }
    foreach ($location in @($config.a.location, $config.b.location, $config.cosmosWitnessRegion)) {
        if ($location -and $location -notmatch '^[a-z0-9]+$') { throw 'Use canonical lowercase Azure region names.' }
    }
    if ($config.cosmosWitnessRegion -and $config.cosmosWitnessRegion -in @($config.a.location, $config.b.location)) {
        throw 'The optional Cosmos quorum region must differ from both app regions.'
    }
    $cidr = $config.operatorCidr.Split('/')
    $ip = $null
    if ($cidr.Count -ne 2 -or -not [Net.IPAddress]::TryParse($cidr[0], [ref]$ip) -or
        $ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or $cidr[1] -ne '32') {
        throw 'operatorCidr must be the operator public IPv4 /32, never a broad network.'
    }
    foreach ($side in @('a', 'b')) {
        $region = $config.$side
        $project = [uri]$region.projectEndpoint
        $toolbox = [uri]$region.toolboxEndpoint
        if ($project.Scheme -ne 'https' -or $toolbox.Scheme -ne 'https' -or
            $project.Host -ne $toolbox.Host -or
            $project.UserInfo -or $toolbox.UserInfo -or $project.Query -or $toolbox.Query -or
            $project.Fragment -or $toolbox.Fragment -or
            -not $toolbox.AbsolutePath.StartsWith($project.AbsolutePath.TrimEnd('/') + '/toolboxes/') -or
            -not $toolbox.AbsolutePath.EndsWith('/mcp')) { throw "Invalid $side project/toolbox endpoints." }
        if (-not $region.projectResourceId.StartsWith("/subscriptions/$($config.subscriptionId)/resourceGroups/")) {
            throw 'Foundry project resource IDs must belong to the configured subscription.'
        }
    }
    if (([uri]$config.a.projectEndpoint).Host -eq ([uri]$config.b.projectEndpoint).Host) {
        throw 'Regional Foundry projects must use distinct regional account hosts.'
    }
    return $config
}

function Connect-Drill {
    param($Config)
    $null = Invoke-Az -Arguments @('account', 'set', '--subscription', $Config.subscriptionId)
    $account = Invoke-Az -Arguments @('account', 'show')
    if ($account.id -ne $Config.subscriptionId -or $account.environmentName -ne 'AzureCloud') {
        throw 'This harness requires the configured Azure public-cloud subscription.'
    }
}

function Get-DtsState {
    param([string]$SchedulerId)
    Invoke-Az -Arguments @('rest', '--method', 'get', '--uri',
        "https://management.azure.com$SchedulerId/failoverInstances/default?api-version=$script:DtsVersion")
}

function Wait-Drill {
    param([scriptblock]$Probe, [string]$Description, [int]$TimeoutSeconds = 1800)
    $until = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        if (& $Probe) { return }
        Start-Sleep -Seconds 10
    } while ([DateTime]::UtcNow -lt $until)
    throw "Timed out: $Description. Inspect live state; do not blindly repeat a promotion."
}

function Stop-RegionalApps {
    param($State, [string]$Side)
    foreach ($name in @($State.inventory.$Side.apiName, $State.inventory.$Side.workerName)) {
        $revisions = @(Invoke-Az -Arguments @('containerapp', 'revision', 'list', '-g', $State.resourceGroup, '-n', $name))
        foreach ($revision in $revisions) {
            if ($revision.properties.active) {
                $null = Invoke-Az -Arguments @('containerapp', 'revision', 'deactivate', '-g', $State.resourceGroup,
                    '-n', $name, '--revision', $revision.name)
            }
        }
        Wait-Drill -Description "$name has no replicas" -Probe {
            $current = @(Invoke-Az -Arguments @('containerapp', 'revision', 'list', '-g', $State.resourceGroup, '-n', $name))
            foreach ($revision in $current) {
                $replicas = @(Invoke-Az -Arguments @('containerapp', 'replica', 'list', '-g', $State.resourceGroup,
                    '-n', $name, '--revision', $revision.name))
                if ($revision.properties.active -or $replicas.Count -gt 0) { return $false }
            }
            return $true
        }
    }
}

function Set-RegionalApp {
    param($State, [string]$Side, [string]$Kind, [long]$Epoch, [bool]$Admit)
    $name = if ($Kind -eq 'api') { $State.inventory.$Side.apiName } else { $State.inventory.$Side.workerName }
    $admission = if ($Admit) { '1' } else { '0' }
    $suffix = 'dr-' + [guid]::NewGuid().ToString('N').Substring(0, 10)
    $null = Invoke-Az -Arguments @('containerapp', 'update', '-g', $State.resourceGroup, '-n', $name,
        '--min-replicas', '1', '--max-replicas', '1', '--revision-suffix', $suffix,
        '--set-env-vars', "FENCING_EPOCH_$($Side.ToUpper())=$Epoch", "ADMIT_RUNS_$($Side.ToUpper())=$admission")
    $app = Invoke-Az -Arguments @('containerapp', 'show', '-g', $State.resourceGroup, '-n', $name)
    $null = Invoke-Az -Arguments @('containerapp', 'revision', 'activate', '-g', $State.resourceGroup, '-n', $name,
        '--revision', $app.properties.latestRevisionName)
}

function Get-ApiBase {
    param($State, [string]$Side)
    $app = Invoke-Az -Arguments @('containerapp', 'show', '-g', $State.resourceGroup, '-n', $State.inventory.$Side.apiName)
    return "https://$($app.properties.configuration.ingress.fqdn)"
}

function Test-RegionalHealth {
    param([string]$Base, [string]$Side)
    try { return ((Invoke-RestMethod "$Base/healthz" -TimeoutSec 30).region -eq $Side) }
    catch {
        $type = $_.Exception.GetType().FullName
        if ($_.Exception -is [Net.WebException] -or $_.Exception -is [OperationCanceledException] -or
            $type -in @('Microsoft.PowerShell.Commands.HttpResponseException', 'System.Net.Http.HttpRequestException')) {
            Write-Warning "Regional health not ready: $($_.Exception.Message)"
            return $false
        }
        throw
    }
}

function Assert-Tokens {
    if (-not $env:API_TOKEN -or -not $env:APPROVAL_TOKEN -or
        [Math]::Min($env:API_TOKEN.Length, $env:APPROVAL_TOKEN.Length) -lt 24 -or
        $env:API_TOKEN -eq $env:APPROVAL_TOKEN) { throw 'Set distinct API_TOKEN and APPROVAL_TOKEN values of at least 24 characters.' }
}

function Save-DrillEvent {
    param([string]$Directory, [string]$Name, $Details)
    $stamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssfffffffZ')
    Write-JsonFile @{ observedAt = [DateTime]::UtcNow.ToString('o'); event = $Name; details = $Details } `
        (Join-Path $Directory "$stamp-$Name.json")
}
