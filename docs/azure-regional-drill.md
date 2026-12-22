# Azure regional failover and failback lab

This runbook deploys the **DTS credit-review path**, then runs one review across A -> B -> A.
It preserves the run ID, validates previously committed memos/outbox records, and deliberately
keeps approvals pending so the *same unfinished run* proves failover and failback.
Use a dedicated non-production subscription/resource group and synthetic data only.

**No Azure region can be switched off by these scripts.** The repeatable fault stops all API
and worker revisions in A and verifies there are no replicas. DTS, Cosmos, Foundry and Search
remain available. This is a workload-unavailability drill with a **planned DTS promotion**.
A genuine primary-DTS outage is a different, optional forced-promotion exercise in section 9.
Do not present the simulated drill as evidence of actual Azure regional disaster behavior.

## 1. Architecture, ownership and cost

| Component | Provisioned by the lab |
| --- | --- |
| Compute | Separate Container Apps environments, API and worker in A/B; one active worker replica, single-revision mode |
| DTS | Equal Dedicated schedulers; `creditreview` created only on A; DR pairing copies its hub to initially empty B |
| Business state | Single-write Cosmos NoSQL, Strong consistency, `/runId` container; automatic failover enabled |
| Cosmos quorum | Example adds a **third data-only region** (`cosmosWitnessRegion`); application/Foundry/DTS remain in two regions |
| Fixtures | Two independent LRS storage accounts with identical generated synthetic blobs, no cross-region blob dependency |
| Image | One immutable image digest in Premium ACR with B geo-replication; no new build is needed during failover |
| Identity | Regional user-assigned managed identities, explicit runtime RBAC; no account keys or ACR passwords |
| Monitoring | Independent regional Log Analytics workspaces and Application Insights |
| Ingress | Regional HTTPS URLs restricted to the operator's public IPv4 `/32`; no Front Door/DNS is provisioned |
| Existing dependencies | Regional Foundry projects/models/toolboxes, Search knowledge bases, Web IQ/A2A agent and their service identities |

Strong consistency with **only two Cosmos regions** cannot use dynamic quorum when a region
stops acknowledging writes. Keep the third data region for a genuine region-loss exercise.
Setting `cosmosWitnessRegion` to `""` is acceptable for the repeatable *app-only* simulation,
not proof that writes remain available during actual loss of either Cosmos region.
No consistency level is weakened by the scripts.

Both Dedicated schedulers are billed even on standby. Premium ACR/geo-replication, Cosmos in
every configured region, Container Apps, logs, Search, model tokens and Foundry tools also cost
money. Set a budget and expiration time before deployment. Allow 30-60+ minutes for initial
provisioning and additional time for model/tool availability and RBAC propagation.

The scripts never automatically fail over on an HTTP error. The operator owns the promotion.
Every switch reserves a larger epoch in the state file **before** mutation. Never run two
operator shells against the same deployment, restore an older state file, issue the new epoch
to old workers, or manually reactivate an old revision.

## 2. Prerequisites and regional dependency parity

Use Windows PowerShell 5.1 or PowerShell 7 from the repository root, Azure CLI with Bicep,
and Python 3.13 for the Azure SDK environment. The offline simulator needs no SDK packages.
Keep the operator workstation outside the region being faulted. Its public IPv4 must remain
the configured `/32`; if VPN/NAT changes, change the ingress allowlist deliberately.

Required deployment permissions: resource creation in the new resource group, scheduler DR
Contributor permissions, role-assignment permissions for runtime scopes **including the two
existing Foundry projects**, Cosmos SQL role-assignment permissions and ACR build/push.
Runtime identities receive Azure AI User on their own project, DTS Data Contributor on their
own replicated hub, Blob Data Reader on their own account, Cosmos data contributor on the
runs container, and AcrPull. The operator gets Blob Data Contributor to upload fixtures.
The deployment uses Microsoft Graph to resolve the signed-in user/service-principal object ID.
If directory lookup is restricted, have an administrator perform the deployment using an
identity allowed to resolve that object.

Before deploying, prepare and verify these external dependencies in **each** region:

1. A Foundry project with the same chat deployment name, exact model/version, RAI policy and
   adequate quota. Check availability on the test date; do not assume the sample regions
   support every preview tool/model.
2. The same embedding version and Search-backed `credit-policy` knowledge base indexed from
   [`policy\woodgrove-commercial-credit.md`](../policy/woodgrove-commercial-credit.md).
   Verify retrieval citations in each region.
3. The regional toolbox described by
   [`tooling\credit-review-tools.yaml`](../tooling/credit-review-tools.yaml). The app expects
   `knowledge_base_retrieve` (raw or its documented prefixed alias) and `web_intel`.
   The default `web_intel` is the read-only A2A path to an agent with Web IQ. Bing is disabled.
   Record the published/default toolbox version, MCP endpoint, agent version, model versions
   and successful regional tool traces. This lab does not create an equivalent Web IQ/Search
   dependency by guessing a preview API.
4. Tool/service identity access to Search, knowledge sources, models and A2A targets.
   The app's managed identity grant does **not** substitute for these identities' permissions.
5. Distinct regional project hosts, working outbound access from Container Apps, TLS, and no
   accidental B connection to A's Search or toolbox. Validate with a baseline after promotion
   to B, not with the secondary DTS health endpoint (it intentionally returns 503).

Use the live Microsoft references before the drill:
[DTS DR setup and operations](https://learn.microsoft.com/azure/durable-task/scheduler/disaster-recovery-configure),
[DTS managed identity](https://learn.microsoft.com/azure/durable-task/scheduler/durable-task-scheduler-identity),
[Foundry toolbox](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/toolbox),
[Cosmos consistency/dynamic quorum](https://learn.microsoft.com/azure/cosmos-db/consistency-levels),
[Cosmos failover management](https://learn.microsoft.com/azure/cosmos-db/how-to-manage-database-account),
[ACR geo-replication](https://learn.microsoft.com/azure/container-registry/container-registry-geo-replication).
The DTS script pins the documented **`2026-07-01-preview`** API. Confirm both regions support
Dedicated DTS DR and that your subscription has capacity before creating resources.

## 3. Prepare the operator shell

```powershell
az login
python -m venv .venv
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install -r requirements-azure.txt
Copy-Item .\scripts\azure\config.example.json .\.runtime-config.json
```

Edit `.runtime-config.json`: subscription ID; a **new** `rg-*` group; a globally unique 3-8
character lowercase/alphanumeric prefix; public operator IPv4 `/32`; regional project
resource IDs/endpoints and toolbox MCP endpoints; matching chat deployment; third Cosmos
region; and actual toolbox/version evidence. The two projects must be in the configured
subscription. Keep the published `web_intel` alias for this lab. Do not put tokens in JSON.

Set two independent high-entropy tokens in the shell. These are demo bearer credentials,
not production identity/authorization. Avoid shell transcripts, `--debug`, command-line token
arguments, screen-sharing tokens and storing them in source control.

```powershell
function New-DrillToken {
    $bytes = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes); [Convert]::ToBase64String($bytes) }
    finally { $rng.Dispose() }
}
$env:API_TOKEN = New-DrillToken
$env:APPROVAL_TOKEN = New-DrillToken
```

Retain them in an approved secret store if the shell will be closed. Reopening the shell
requires the **same** tokens deployed to the APIs; generating new ones will cause 401.
The app deployment reads secure Bicep parameters from environment variables, not token
arguments or a token file. Tokens are stored as Container Apps secrets; restrict control-plane
access accordingly. API ingress is an IP-restricted lab endpoint, not a production gateway.
For untrusted/shared clients, add an authenticated gateway with deadlines/rate limits before use.

Verify tools first:

```powershell
az bicep version
az containerapp --help
az monitor log-analytics query --help
```

If a command reports a missing CLI extension or Bicep executable, install only that missing
component (`az extension add --name containerapp`, `az extension add --name log-analytics`,
or `az bicep install`) and retry. The scripts use `az rest` for DTS, so do not require the
`durabletask` extension.

Optional offline checks:

```powershell
python -m unittest discover -s tests -v
.\tests\Test-AzureScripts.ps1
.\tests\Test-AzureDeployment.ps1
```

## 4. Deploy and establish the A baseline

```powershell
.\scripts\azure\Deploy-Drill.ps1 -ConfigPath .\.runtime-config.json `
  -Python $python -Apply -FoundryParityVerified
$statePath = '.runtime\azure-drill\state.json'
$evidence = "evidence\drill-$([DateTime]::UtcNow.ToString('yyyyMMddTHHmmss'))"
.\scripts\azure\Invoke-Drill.ps1 -Action Status -StatePath $statePath -EvidenceDirectory $evidence
. .\scripts\azure\Common.ps1
$s = Get-Content -Raw $statePath | ConvertFrom-Json
$baseA = Get-ApiBase $s a
$baseB = Get-ApiBase $s b
```

Deployment refuses an existing resource group/state. It provisions the core, pairs the
schedulers before workers, grants identities, uploads fixtures, builds a single image digest,
deploys A active/B stopped, and checks A health. It sets approval expiry to **120 minutes**
and pacing to 60 seconds so faults can be staged before completion.

The `/healthz` success checks admission and the selected DTS endpoint only. It is not proof
that Cosmos, Blob, model or tools work. Complete a real synthetic review:

```powershell
$baselineA = "baseline-a-$([guid]::NewGuid().ToString('N'))"
& $python -m credit_review.evidence start --live --base $baseA --run-id $baselineA
if ($LASTEXITCODE -ne 0) { throw 'Baseline submission failed; reconcile using the same ID.' }
& $python -m credit_review.azure_drill wait --live --base $baseA --run-id $baselineA `
  --until completed --approve-pending --timeout 3600 --output "$evidence\baseline-a.json"
if ($LASTEXITCODE -ne 0) { throw 'Baseline failed. Do not inject a fault.' }
```

`--approve-pending` is explicit authorization to approve both synthetic reviews automatically.
Without that flag, no decisions are sent. Success requires completed DTS and business state,
12 cited memos, two approved requests/outcomes, one summary, and exactly 17 committed outbox
keys. It is not just a successful HTTP response.

If deployment fails partway, **do not delete/recreate state or re-run deployment blindly**.
Inspect `drill-core`/`drill-apps-*` deployment operations and the resource group. Pairing/RBAC/
SDK/tool failures are blockers, not a signal to promote. State is written after core creation;
if failure occurred earlier, use the Azure deployment record to identify the dedicated group's
partial resources. Repair explicitly or remove the dedicated group after checking its contents.

## 5. Stage an unfinished run and make A unavailable

Start a new run, then wait for the first officer approval. Do **not** approve it yet.
With concurrency three, later groups cannot all finish while `o05` is waiting.

```powershell
$run = "regional-$([guid]::NewGuid().ToString('N'))"
& $python -m credit_review.evidence start --live --base $baseA --run-id $run
if ($LASTEXITCODE -ne 0) { throw 'Submission failed; reconcile using the same ID.' }
& $python -m credit_review.azure_drill wait --live --base $baseA --run-id $run `
  --until o05 --timeout 1800 --output "$evidence\before-fault.json"
if ($LASTEXITCODE -ne 0) { throw 'Run did not reach the expected pause.' }

.\scripts\azure\Invoke-Drill.ps1 -Action Collect -StatePath $statePath -EvidenceDirectory $evidence
.\scripts\azure\Invoke-Drill.ps1 -Action Isolate -Target a -Apply `
  -StatePath $statePath -EvidenceDirectory $evidence
```

The fault starts at the saved `fault-requested` UTC event. API revisions are deactivated
first (admission, status and approvals become unavailable), followed by every worker revision.
The command waits until **no active revisions and no replicas** remain. The
`workload-isolated` event marks verified completion, not the initial fault request.
An in-flight activity may have committed between the earlier snapshot and isolation;
that is not data loss and must be considered when interpreting RPO.

Confirm A cannot serve the run. `Invoke-WebRequest` should fail or return a non-200 response:

```powershell
try {
    $response = Invoke-WebRequest "$baseA/runs/$run" -UseBasicParsing `
      -Headers @{ Authorization = "Bearer $env:API_TOKEN" } -TimeoutSec 30
    throw "Unexpected A response: $($response.StatusCode). Stop the drill."
} catch {
    if ($_.Exception -is [Net.WebException] -or
        $_.Exception.GetType().FullName -in @('Microsoft.PowerShell.Commands.HttpResponseException', 'System.Net.Http.HttpRequestException')) {
        Write-Host "Expected A unavailability: $($_.Exception.Message)"
    } else { throw }
}
```

Also retain the control-plane inventory showing no A active revisions/replicas. A client
timeout by itself does not prove isolation. Do not submit a replacement run ID.
The B API is still stopped and secondary DTS business calls are expected to fail with 503.

## 6. Promote B, validate, and route the operator client

Because the simulated fault leaves DTS A reachable, use **Planned**, not Forced:

```powershell
.\scripts\azure\Invoke-Drill.ps1 -Action Switch -Target b -Mode Planned -Apply `
  -StatePath $statePath -EvidenceDirectory $evidence
& $python -m credit_review.azure_drill wait --live --base $baseB --run-id $run `
  --until owner --region b --epoch 2 --timeout 600 --output "$evidence\b-owner.json"
if ($LASTEXITCODE -ne 0) { throw 'No B ownership. Leave admission disabled.' }
& $python -m credit_review.azure_drill verify "$evidence\before-fault.json" "$evidence\b-owner.json"
if ($LASTEXITCODE -ne 0) { throw 'Business state changed or was lost. Stop.' }
```

For the first switch the epoch is 2. On subsequent drills **read the current epoch from
state** rather than reusing 2/3.

Switching stops both sides, reserves the epoch, calls the current secondary's documented
`failover` endpoint **once**, polls for `Primary` **and** `failoverState: Succeeded`, moves
Cosmos write priority to B (preserving the optional third region), checks the actual Cosmos
write location, then starts the B worker/API with the same epoch and **admission disabled**.
GET status and approval intent remain accessible while new-run admission is disabled.

The pending approval's durable timer should execute a fenced B activity without requiring a
new run submission. Ownership proves a fenced business operation reached Cosmos, **not**
all dependency parity or completion of a new model/tool step.

Approve `o05` in B and continue to the next pause:

```powershell
& $python -m credit_review.evidence approve --live --base $baseB --run-id $run `
  --obligor o05 --decision approved
if ($LASTEXITCODE -ne 0) { throw 'Approval submission failed; retry the same ID and decision.' }
# Retry the SAME decision to exercise approval-intent deduplication (not a new request).
& $python -m credit_review.evidence approve --live --base $baseB --run-id $run `
  --obligor o05 --decision approved
& $python -m credit_review.azure_drill wait --live --base $baseB --run-id $run `
  --until o09 --timeout 1800 --output "$evidence\b-progress.json"
if ($LASTEXITCODE -ne 0) { throw 'B did not make business progress.' }
& $python -m credit_review.azure_drill verify "$evidence\before-fault.json" "$evidence\b-progress.json"
if ($LASTEXITCODE -ne 0) { throw 'Committed records did not survive.' }
.\scripts\azure\Collect-Telemetry.ps1 -RunId $run -StatePath $statePath -EvidenceDirectory $evidence
```

Review B's first **completed** business activity with `region=b`, `epoch=2`, this run ID;
regional Foundry model/tool traces (including policy and web retrieval); citations and toolbox
version. Neither a request-accepted event, a new revision being ready, nor DTS promotion
completion is the recovery timestamp. Missing telemetry is a blocker; allow ingestion latency
and query again. Export DTS history from the scheduler dashboard and Foundry traces separately.

Only after that review:

```powershell
.\scripts\azure\Complete-Switch.ps1 -RunId $run -Apply -RegionalDependenciesVerified `
  -StatePath $statePath -EvidenceDirectory $evidence
$base = $baseB
```

This script confirms the existing run's B fence and healthy DTS state, enables B API admission,
and checks its health. Updating `$base` is the **explicit operator-client routing switch**.
There is no shared floating DTS endpoint, Front Door origin change, DNS propagation test,
automatic gateway failover, or load balancer RTO in this lab. If your deployment uses a gateway,
keep its A origin disabled, verify B health, then change its origin/route using that platform's
approved runbook and capture that timestamp separately.

Run a **separate B baseline** through `$baseB` using the section 4 commands with a fresh ID
and `baseline-b.json`. Leave the original `$run` paused at `o09`, and finish this within its
120-minute approval deadline. Successful B baseline completion proves all twelve reviews,
not just recovery of one checkpoint.

## 7. Recover A without resurrecting old workers

For this simulated fault, A's underlying services never went down. Nevertheless check:
Foundry/toolbox/Search parity, Blob fixture integrity, ACR replication readiness, regional
network/identity health, and A DTS `Secondary`/`provisioningState: Succeeded`.
After a genuine outage, wait for the region and its service dependencies to recover first.

```powershell
.\scripts\azure\Invoke-Drill.ps1 -Action Status -StatePath $statePath -EvidenceDirectory $evidence
.\scripts\azure\Invoke-Drill.ps1 -Action Recover -Target a -Apply -RegionHealthyAttested `
  -StatePath $statePath -EvidenceDirectory $evidence
```

`Recover` removes the fault marker **without starting A's apps**. It refuses to recover a
primary scheduler or a region that is not the isolated former primary. Do not run deployment
again, undo the isolation by activating a previous revision, or promote A while it is still
showing Primary/unknown after a forced failover.

## 8. Fail back the same unfinished run to A

Leave `o09` pending in B so its timer will prove fresh A ownership at the higher epoch.

```powershell
& $python -m credit_review.evidence snapshot --live --base $baseB --run-id $run `
  --label before-failback --output "$evidence\before-failback.json"
if ($LASTEXITCODE -ne 0) { throw 'Capture the pre-failback evidence before proceeding.' }
.\scripts\azure\Invoke-Drill.ps1 -Action Switch -Target a -Mode Planned -Apply `
  -StatePath $statePath -EvidenceDirectory $evidence
& $python -m credit_review.azure_drill wait --live --base $baseA --run-id $run `
  --until owner --region a --epoch 3 --timeout 600 --output "$evidence\a-returned.json"
if ($LASTEXITCODE -ne 0) { throw 'No new A fence. Leave admission disabled.' }
& $python -m credit_review.azure_drill verify "$evidence\before-failback.json" "$evidence\a-returned.json"
if ($LASTEXITCODE -ne 0) { throw 'Failback lost or changed committed state.' }
```

Review the A epoch-3 **completed** activity and scheduler history. A must be Primary/Succeeded,
Cosmos must write in A, B must have no active API/worker revisions, and the original A epoch-1
revisions must remain inactive. Then open admission and finish the original run:

```powershell
.\scripts\azure\Complete-Switch.ps1 -RunId $run -Apply -RegionalDependenciesVerified `
  -StatePath $statePath -EvidenceDirectory $evidence
$base = $baseA
& $python -m credit_review.azure_drill wait --live --base $baseA --run-id $run `
  --until completed --approve-pending --timeout 1800 --output "$evidence\final.json"
if ($LASTEXITCODE -ne 0) { throw 'Final business invariants failed.' }
& $python -m credit_review.azure_drill verify "$evidence\before-fault.json" "$evidence\final.json"
if ($LASTEXITCODE -ne 0) { throw 'Original commits were lost or changed.' }
& $python -m credit_review.azure_drill verify "$evidence\before-failback.json" "$evidence\final.json"
if ($LASTEXITCODE -ne 0) { throw 'B commits were lost or changed.' }
.\scripts\azure\Invoke-Drill.ps1 -Action Collect -StatePath $statePath -EvidenceDirectory $evidence
.\scripts\azure\Collect-Telemetry.ps1 -RunId $run -StatePath $statePath -EvidenceDirectory $evidence
```

Expected ownership history on a fresh lab is A/1 -> B/2 -> A/3; 12 memos; two
approval requests; two approved outcomes; one summary; exactly 17 outbox records.
Every pre-fault and pre-failback memo/commit hash and original commit metadata must survive.
The observer saves hashes, not raw memo payloads or approval intent.

## 9. Optional genuine-outage / forced promotion exercise

Run separately with a **fresh** run and fresh evidence folder after successful planned
rehearsal. Do not simply replace `Planned` with `Forced` in the app-stop simulation.

1. Obtain explicit incident/chaos approval, loss acceptance and an isolation/rollback plan.
   Record the exact blast radius: app network/process loss, DTS data-plane loss, Cosmos
   regional loss, Foundry loss, or a genuine provider regional incident are different faults.
   A Chaos Studio network fault on your compute does not make the managed DTS primary
   unreachable to its own DR service. There is no script here that shuts down a managed region.
2. Start a fresh run in the current primary, pause before `o05`, snapshot and export history,
   then enact your approved fault. Preserve the client-facing fault UTC timestamp and prove
   the **current primary DTS** cannot support planned transition, not just that one client
   cannot connect. Fence/isolate the old workers and old API ingress independently. The
   attestation below means old-region writes cannot race; it does not perform that isolation.
3. Confirm B's regional Foundry/Search/Blob and ACR replica are healthy and that the Cosmos
   account has sufficient surviving Strong-consistency quorum. Keep new admission closed.
   Call forced promotion exactly once, **on the current secondary**:

```powershell
# Example only when A really is the unavailable primary and B the current secondary.
.\scripts\azure\Invoke-Drill.ps1 -Action Switch -Target b -Mode Forced -Apply `
  -AllowDataLoss -PrimaryUnavailableAttested -StatePath $statePath -EvidenceDirectory $evidence
```

4. The script does not read or stop unavailable A. It relies on your explicit isolation
   attestation, polls B DTS to Primary/Succeeded, and requires Cosmos already writable in B.
   It does **not** force Cosmos failover or weaken consistency. Wait for configured Cosmos
   automatic failover and independently verify the surviving business state. If Cosmos needs
   an operator action, follow its separately approved procedure and record any RPO/loss.
5. DTS forced promotion can lose unreplicated history. `409 OperationPending`, a timeout or
   a failed CLI response is **not permission to send another forced POST**. Collect both DR
   states. If B is Primary/Succeeded and only downstream validation was blocked:

```powershell
.\scripts\azure\Invoke-Drill.ps1 -Action Resume -Target b -Apply `
  -AllowDataLoss -PrimaryUnavailableAttested -StatePath $statePath -EvidenceDirectory $evidence
```

   `Resume` uses the reserved epoch and never sends another promotion request. It requires
   a persisted `switching` phase and the original target. If promotion did not complete,
   inspect Azure operation records/contact support; do not edit state to manufacture success.
   The same Resume operation works for a completed planned promotion if a later step failed.
6. Require the same B ownership, commit-preservation, regional trace and original-run checks
   from section 6 before `Complete-Switch`. A missing run/history or changed committed record
   is **data loss/failure**, not a pass. Do not resubmit a missing orchestration and call that
   checkpoint recovery. Recover A as Secondary and perform a **planned failback** only after
   region recovery and replication convergence, using sections 7-8 with the actual epoch.

Forced success does not imply zero RPO or exactly-once model execution. An interrupted
read-only model/tool call can replay before its checkpoint; Cosmos business commits use
stable keys and ETag fencing. No application write fence protects the period before the new
worker first claims the higher epoch, which is why old-region isolation is mandatory.

## 10. Evidence, measurement and pass/fail

Keep all commands on UTC-synchronized machines. Default evidence and state directories are
Git-ignored. Evidence contains run IDs, identity/resource metadata, timestamps and potentially
tool diagnostics: treat it as sensitive, restrict access, and use your retention policy.
Do not include tokens, `.env`, full API payloads, or unredacted personal data in a PR.

| Required measurement | Evidence / pass condition |
| --- | --- |
| Fault scope | Fault approval; `fault-requested` and `workload-isolated`; proof A revisions/replicas are stopped; actual network/service fault artifacts for real outages |
| Promotion | Before/after DTS roles and async `failoverState`; exact request/response timestamps, no assumption that 202 is complete |
| Business RTO | First successfully **completed** target-region business activity at the new epoch minus fault start; report admission/client-route restoration separately |
| RPO / preservation | Compare every captured original memo hash/outbox record; reconcile the last acknowledged business commit against fault time using Cosmos/application audit and DTS history; snapshots alone are not complete RPO measurement |
| Replay | Export scheduler histories/execution attempts and regional model/tool/token telemetry; distinguish replayed reads from duplicate committed business effects |
| Approvals | Original two request keys, duplicate same-decision submission deduplicated, exactly two approved outcomes, no `timed_out` result |
| Fencing | Ownership A/1, B/2, A/3 for this fresh lab; no old live revisions. Isolation does not itself demonstrate a rejected zombie write; local tests cover that invariant, and a separate authorized live stale-writer exercise is needed for Azure proof |
| Dependency locality | Actual B and returned-A project/model/tool/Search traces, published toolbox version evidence, regional Blob accounts and image digest |
| Final state | Original run ID completed in both stores, 12 cited memos and exactly 17 committed records; no changed original commit metadata |

`Collect-Telemetry.ps1` queries both regional workspaces for this run ID. Console activity
completion lines contain `completed run=... region=... epoch=... operation=... step=...`.
Find the earliest target-epoch completion of `load`, `spread`, `checkpoint`, `memo`,
`request`, `outcome`, or `summary`; do not count worker startup, admission or `enter`.
Inspect span properties `wgcr.run_id`, `wgcr.step`, `cloud.region`, `wgcr.fencing_token`.
De-duplicate overlapping console/exporter records by trace/activity identity, not just text.
An empty result can mean ingestion delay, insufficient query permission or missing telemetry,
never automatic success. Collect DTS histories and Foundry/toolbox versions separately.

The scripts do **not** claim full automation of T4/T5 Search/toolbox chaos, T9 native hosted
Responses recovery, T10 toolbox publication, gateway failover, or a provider regional outage.
Those are separate scopes described in the README and field guide. This runbook automates
infrastructure and the DTS multi-region baseline/isolation/takeover/approval/failback lifecycle.

## 11. Abort, reconciliation and cleanup

On any failed gate: stop new submissions, retain the same run ID, collect live state and
evidence, and leave the inactive region stopped. Do not lower an epoch, restore an old state
file, reuse a completed run ID for a different workload, or manually wake an old worker.
If already `awaiting-validation`, repair the target dependency and re-run observation/
`Complete-Switch`; do not issue another Switch. If `switching`, use the read-only inventory
and the Resume rules above. If `isolating` after a control-plane failure, explicitly finish
isolation and reconcile replicas/roles before changing the local phase; no automatic recovery
is safe when source isolation is unknown.

Before deletion export all evidence and any needed DTS/Foundry histories. Destruction is
restricted to the exact tagged lab group; the script first stops both sides, identifies the
live DTS primary, removes its DR pairing and waits for deletion, removes its recorded grants
on the *existing* Foundry projects, then deletes the dedicated group:

```powershell
.\scripts\azure\Remove-Drill.ps1 -ConfirmResourceGroup rg-creditreview-drill `
  -StatePath $statePath -Apply
Remove-Item Env:\API_TOKEN, Env:\APPROVAL_TOKEN
```

Replace the confirmation name with your configured group. Existing Foundry/Search resources
and local evidence are intentionally retained and **continue billing** if applicable.
If deployment never produced valid scheduler pairing/state, inspect the partial deployment
and use approved Azure cleanup instead; the normal removal script fails closed on unknown
roles or inaccessible regions. Check the subscription for residual charges/resources.

## Files and validation boundary

`infra\main.bicep` / `regional.bicep`: core infrastructure;
`infra\apps.bicep` / `apps.bicepparam`: identical digest deployments with secure parameters;
`scripts\azure\Deploy-Drill.ps1`: initial setup;
`Invoke-Drill.ps1`: status, isolation, promotion, continuation and recovery;
`Complete-Switch.ps1`: validation-gated admission;
`Collect-Telemetry.ps1`: evidence queries;
`Remove-Drill.ps1`: guarded cleanup;
`python -m credit_review.azure_drill`: bounded waits, business invariants and fail-closed hash checks.

Bicep compilation, mocked PowerShell state-machine checks and Python tests are offline
validation only. No live Azure deployment, SDK/model/tool interoperability, regional fault,
RTO/RPO or failover/failback result is asserted by adding these files.
