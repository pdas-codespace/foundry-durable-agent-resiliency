[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')][string]$RunId,
    [string]$StatePath = '.runtime\azure-drill\state.json',
    [string]$EvidenceDirectory = 'evidence\azure-drill',
    [ValidateRange(1, 168)][int]$Hours = 4
)
. "$PSScriptRoot\Common.ps1"
$state = Get-Content -Raw $StatePath | ConvertFrom-Json
Connect-Drill $state
$query = @"
union isfuzzy=true withsource=Source ContainerAppConsoleLogs_CL, AppTraces, AppDependencies, AppRequests, AppExceptions
| where TimeGenerated > ago(${Hours}h)
| where tostring(pack_all()) contains '$RunId'
| extend Detail = coalesce(tostring(column_ifexists('Log_s', '')), tostring(column_ifexists('Message', '')), tostring(column_ifexists('Name', '')))
| project TimeGenerated, Source, Detail, Properties=column_ifexists('Properties', dynamic({})),
    OperationId=column_ifexists('OperationId', '')
| order by TimeGenerated asc
"@
foreach ($side in @('a', 'b')) {
    $result = Invoke-Az -Arguments @('monitor', 'log-analytics', 'query', '--workspace', $state.inventory.$side.workspaceId,
        '--analytics-query', $query, '--timespan', "PT$($Hours)H")
    Save-DrillEvent $EvidenceDirectory "telemetry-$side" @{ runId = $RunId; rows = $result }
}
Write-Host 'Telemetry saved. Empty/missing target completion rows are NOT a pass; allow for ingestion delay and inspect DTS/Foundry history.'
