# Two-region durable credit review

Run a synthetic twelve-obligor credit review, pause it for officer approval, and move it from region A to region B without duplicating a memo or approval. The local simulator needs **Python 3.13, no Azure credentials, and no packages**. The optional Azure entry points connect to provisioned resources.

**Read the [offline field guide](guide.html):** open `guide.html` in a browser (`Start-Process .\guide.html` in PowerShell).

**Run the Azure lab:** follow the [step-by-step regional test runbook](docs/azure-regional-drill.md). It includes Bicep provisioning, regional deployment/RBAC/fixtures, baseline checks, staged application unavailability, DTS/Cosmos takeover, same-run failback, evidence collection and guarded cleanup. Foundry models/toolboxes/Search must first pass the documented parity checklist. The repeatable fault stops regional applications, not an actual Azure region; forced DTS promotion is a separate explicit data-loss operation.

## Run locally

```powershell
python -m unittest discover -s tests -v
python -m credit_review local start demo
python -m credit_review local run demo
python -m credit_review local approve demo o05 approved
python -m credit_review local --region b --epoch 2 run demo
python -m credit_review local approve demo o09 approved
python -m credit_review local --region b --epoch 2 run demo
python -m credit_review local status demo
```

Use a fresh run ID and one local worker at a time. The first run pauses at `o05` and the second at `o09`; both pauses are expected. The status shows 12 memos, two approval requests, two outcomes and one summary. `local history demo` exposes checkpoint executions; `local advance demo 1800` advances the virtual approval clock without sleeping. `local lose-latest demo N` deliberately removes the last N simulated checkpoints, not the business commits. This destructive simulator command is for throwaway drill IDs only.

### What survives

DTS owns the orchestration history, agent entity sessions, durable timers and external events. A region-local worker binds all model/tool calls to its own Foundry project and toolbox. The Cosmos run aggregate holds the ownership fence, watermarks, committed outbox, materialized memos, approvals and summary. The **single `/runId` document** intentionally differs from the spec's four containers: Cosmos transactions cannot span containers, so an ETag-conditional replacement makes fencing, idempotency and payload changes atomic. This reference is sized for 12 synthetic obligors and is subject to Cosmos's item size limit; for larger batches use a single physical partition with multiple typed items and a transactional batch.

The worker checks the epoch and region before returning even an existing side effect. A higher operator-supplied epoch takes ownership; equal epochs only permit the same region. Do not run old workers with newly issued epochs. An approval API saves intent atomically before waking DTS; a periodic durable timer rechecks intent if wake delivery fails. The committed outcome never changes on replay. This guards writes once B has taken the fence, not during the interval before B's first fenced activity. A strong consistency account offers the clearest drill interpretation; if using bounded staleness, record the bound, use one write region, and don't claim that surviving state is immune to data loss during forced failover.

## Connect to existing Azure resources

The application entry points do not provision, pair, deploy, fail over, or mutate Azure infrastructure. Use the opt-in scripts in the [Azure lab runbook](docs/azure-regional-drill.md), or provision the resources yourself as below. Setting `.env` alone does not create the following dependencies. Check the live [DTS DR docs](https://learn.microsoft.com/azure/durable-task/scheduler/disaster-recovery-configure) and [Foundry toolbox docs](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/toolbox) before using preview features.

1. Use two equal Dedicated DTS schedulers, one fresh isolated hub (`creditreview`) on A, and pair A/B before starting workers. Keep B's worker on B's scheduler, not A's. Verify each scheduler's region, support, quota and role on the actual drill date.
2. In each Foundry project, deploy matching chat and embedding model versions, connect that region's Search-backed `credit-policy` knowledge base, and build a local toolbox from the [parity manifest](tooling/credit-review-tools.yaml). Check the actual MCP names: `knowledge_base_retrieve` (raw or `credit_policy_kb___knowledge_base_retrieve`) and `web_intel`. `web_intel` is the A2A path to a prompt agent with direct Web IQ; the distinct Bing path is disabled by default. Check the toolbox version, RBAC, RAI policy and read-only tool behavior in each project. Index the same [compact synthetic policy](policy/woodgrove-commercial-credit.md) into both knowledge bases. It covers the implemented rules, not the spec's 25-page corpus.
3. Create one single-write Cosmos NoSQL account across both regions and the `runs` container partitioned by `/runId`. Upload identical JSON fixtures to `obligors` in both regional storage paths (or verify their replication). Grant runtime identities DTS data access, Foundry User, Cosmos data access and Blob Data Reader; grant the regional Foundry/Search identities their retrieval and model roles. Verify permissions and data-plane routing before admitting traffic.
4. Set the example values, using CLI login on a workstation or managed identity in a deployed app. Use independent, high-entropy demo bearer tokens and private networking/TLS in front of the API. It is not a production identity or authorization implementation. Use a front end that rejects malformed HTTP, applies rate limits and request deadlines, and does not expose the raw worker or API publicly.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-azure.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m credit_review fixtures .runtime\obligors
# Fill .env and upload the generated fixtures to both configured locations.
# Sign in with `az login` if using your Azure CLI identity on this workstation.
# Use separate terminals for the worker and API:
.\.venv\Scripts\python.exe -m credit_review azure --region a worker
.\.venv\Scripts\python.exe -m credit_review azure --region a api --port 8080
```

Use the same Docker image in both regions if hosting in Container Apps. Pass `--region a worker` or `--region a api --host 0.0.0.0`, substituting `b` in region B. Never bake `.env`, evidence, or generated data into an image. Use independently configured regional App Insights connection strings to enable the optional exporter.

### Live operator drill

Start with a fresh ID and a healthy A. Use `POST /runs/{id}` and `GET /runs/{id}` with `Authorization: Bearer <API_TOKEN>`. Use `POST /runs/{id}/approvals/o05` (or `o09`) with `Authorization: Bearer <APPROVAL_TOKEN>` and JSON `{"decision":"approved"}`. An HTTP `202` approval indicates durable intent, not a committed outcome. If a regional API or Cosmos is unavailable, retry the same ID and decision; do not use a new ID. Cosmos admission and DTS scheduling are separate operations; retry a failed submission with the same ID to reconcile it. `/healthz` checks admission and the local DTS endpoint; it is not a dependency parity probe.

With the two tokens available as environment variables **in your request shell**, not just in the server's `.env`:

```powershell
$base = 'http://127.0.0.1:8080'
$run = "drill-$([guid]::NewGuid().ToString('N'))"
$caller = @{ Authorization = "Bearer $env:API_TOKEN" }
$officer = @{ Authorization = "Bearer $env:APPROVAL_TOKEN" }
Invoke-RestMethod "$base/runs/$run" -Headers $caller -Method Post
$status = Invoke-RestMethod "$base/runs/$run" -Headers $caller
$status.approvals
# Send only once o05 appears pending. Repeat for o09 when it appears pending.
Invoke-RestMethod "$base/runs/$run/approvals/o05" -Headers $officer -Method Post `
  -ContentType 'application/json' -Body '{"decision":"approved"}'
```

For planned takeover, stop admission in A. Prepare B's worker with a higher `FENCING_EPOCH_B` **before it can receive work**, and promote DTS B using the documented operator procedure. Confirm the write path for Cosmos in B, B's worker activity and the new fence, then enable B admission and route traffic to B. On failback, use an epoch strictly greater than B's. For forced takeover, isolate A, use the current secondary's supported forced promotion operation, and separately verify Cosmos write authority and Front Door origin health. Do not equate either control-plane operation with receipt of B's first completed step. Ensure the API and worker in each region use the same epoch and admission is only active on the intended region. For partial toolbox/Search failure, choose repair-in-place or planned failover explicitly; invalid model/tool output retries for a bounded interval, then fails. A failed orchestration is not silently restarted.

| Drills | Credential-free evidence | What still needs Azure |
| --- | --- | --- |
| T0, T1 | 12 memos, 2 approvals, summary and citations; reopening the driver does not repeat checkpointed steps | Regional model and tool calls, A/B baseline, worker crash recovery |
| T2, T3, T7, T8 | Keep checkpoints on planned move, lose a memo checkpoint on forced move, reuse the original commit, reject a stale writer, fail back without re-executing completed steps | DTS and Cosmos control plane, actual replication, RTO/RPO, model token replay |
| T4, T5 | Inject an S3 dependency failure; resume in B only after operator takeover | Verify both real fault modes, tool-specific traces and continued web availability |
| T6 | Persist a decision before promotion, deduplicate the resubmission, reject changes and late decisions | Front Door/backend availability and durable event/timer behavior during promotion |
| T9 | The native hosted adapter is exercised with simulated agents and business storage; a separate model-free probe is also provided | Real SDK execution, hosted deployment, regional isolation and crash recovery |
| T10 | The market tool's allowed MCP name can be changed without source changes | Actual Web IQ availability, toolbox version publication, regional calls and version evidence |

Capture per-run scheduler history, both toolbox versions, timestamps for fault and B's first completed step, Cosmos outbox records, original-vs-resumed memo comparisons, and counts of lost/replayed steps and stale writes. Activity spans carry `wgcr.run_id`, `wgcr.step`, `cloud.region` and `wgcr.fencing_token`; use DTS history and Foundry monitoring for agent/token/tool evidence. Local output is not Azure DR evidence. No live resources or fault injection were exercised by this change.

### Opt-in evidence collection

The harness contacts **only the URL you provide**; it never changes Azure infrastructure or performs a failover. Set the same `API_TOKEN` and `APPROVAL_TOKEN` in your request shell. Use HTTPS for non-loopback origins. Each network operation requires `--live`; an approval is a real state change. On a fresh run, for example:

```powershell
$base = 'http://127.0.0.1:8080'
$run = "drill-$([guid]::NewGuid().ToString('N'))"
python -m credit_review.evidence start --live --base $base --run-id $run
python -m credit_review.evidence snapshot --live --base $base --run-id $run --label before --output evidence\before.json
# Perform the operator-controlled fault and recovery; route $base to the active API.
python -m credit_review.evidence snapshot --live --base $base --run-id $run --label after --output evidence\after.json
python -m credit_review.evidence compare evidence\before.json evidence\after.json
# When o05 is pending and an officer authorizes it:
python -m credit_review.evidence approve --live --base $base --run-id $run --obligor o05 --decision approved
```

Use fresh evidence filenames for each drill. Snapshots contain hashes instead of memo and outbox payloads, and omit approval intent and API tokens, but still contain run IDs, worker names, timestamps and operational metadata: handle them as sensitive. The `evidence` directory is ignored by Git; files saved elsewhere may not be. Snapshots compare persisted items, not executions: they cannot establish zero duplicate external effects, lost steps, token replay, stale-write rejection, or RTO. Independently collect scheduler history, fault time, **first completed** B step, telemetry and any required approval/failover evidence. An absent, unavailable or changed record is not a pass.

### T9: hosted boundary comparison

`credit_review.hosted_credit` runs the **same four agents, toolbox middleware, synthetic blob fixtures, review rules, approvals and Cosmos outbox** as the DTS path. It uses a native Responses workflow, with one operation per checkpointable superstep and `resilient_background=True`. The adapter executes obligors **sequentially**, even when `MAX_PARALLEL_OBLIGORS` is greater than one; this is a comparison workload, not equivalent throughput. A model or tool call interrupted before its checkpoint can be repeated; the Cosmos outbox deduplicates the business commits. The model/tool calls must remain read-only. Approval intent is polled from Cosmos approximately every 15 seconds, not sent as a DTS event.

The host and approval ingress require the existing Foundry, Blob and Cosmos resources and identities described above, but do not use DTS. Set `HOSTED_REGION=a` in `.env`, use a fresh run ID, and start these in separate terminals after configuring and authenticating. `AGENTSERVER_STATE_ROOT` must point to a dedicated local directory retained across restarts; use Linux/WSL2 or a container for the documented crash exercise. Do not reuse a shared state directory.

```powershell
python -m credit_review azure --region a hosted-approvals --port 8080
python -m credit_review.hosted_credit
```

In another terminal, with the API tokens in that shell, submit the stored background response to the local host:

```powershell
$run = "hosted-$([guid]::NewGuid().ToString('N'))"
$inputJson = @{ run_id = $run } | ConvertTo-Json -Compress
$body = @{ input = $inputJson; store = $true; background = $true } | ConvertTo-Json -Compress
$response = Invoke-RestMethod 'http://127.0.0.1:8088/responses' -Method Post -ContentType 'application/json' -Body $body
$response.id
Invoke-RestMethod "http://127.0.0.1:8088/responses/$($response.id)"
# After a request appears in the business state, use the same approval command as above.
python -m credit_review.evidence snapshot --live --base http://127.0.0.1:8080 --run-id $run --label hosted --output evidence\hosted.json
python -m credit_review.evidence approve --live --base http://127.0.0.1:8080 --run-id $run --obligor o05 --decision approved
```

The hosted approval ingress accepts status and approval requests only; start runs through `/responses`. It does not require DTS, and its status returns `dtsStatus: null`. Keep both local endpoints private; use authenticated TLS at any network boundary. Approve `o09` after its request appears. Do not start another hosted response with the same run ID concurrently. The adapter does not provide a hosted deployment manifest; to use the included container image, override its entrypoint with `python -m credit_review.hosted_credit` and configure each hosted deployment's runtime, identity, network and state store.

For T9, capture the A response ID and stream, crash the A host after several completed steps, restart against the **same** A state store, and inspect/reconnect to that response. For B, isolate A, give B a higher fencing epoch, and create a **new** response with the same input against a separate B host/state store. B has no A checkpoint and re-executes the review; shared Cosmos business commits are reused, not duplicated. A same-named input is not the same response or checkpoint. Verify this against live output and the outbox rather than assuming it. Microsoft's [crash-recovery walkthrough](https://learn.microsoft.com/azure/foundry/agents/how-to/deploy-resilient-agent) documents the Responses reconnect protocol.

The model-free `python -m credit_review.hosted_probe` remains available for an isolated twelve-step checkpoint experiment without Azure model or business dependencies. **Neither hosted adapter has been run against the pinned SDK or Azure in this workspace**: the Python package endpoint failed its TLS handshake during validation. Offline tests exercise the hosted engine, approval ingress and SDK adapter with stubs; they do not prove hosted recovery or deployment compatibility.

### T10: toolbox version transition

If direct Web IQ is supported in both target regions, publish and promote the tool version yourself using the current Foundry documentation. Preserve the existing `web_intel` MCP alias where supported; otherwise set `WEB_INTEL_TOOL_NAME` to the actual discovered MCP name in **both** worker environments and restart them. The name is explicitly allowlisted; Bing remains separately opt-in. Tool success logs record the invoked name, not the resolved toolbox version. Inspect each project's published/default version and its monitoring traces independently; do not infer direct Web IQ or version parity from a successful call alone. The availability, published version, tool semantics and regional calls have not been verified here.
