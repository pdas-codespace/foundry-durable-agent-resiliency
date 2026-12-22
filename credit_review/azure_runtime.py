"""DTS worker and a minimal authenticated drill API for existing Azure resources."""

import hmac
import json
import logging
import os
import signal
import socket
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event
from urllib.parse import urlsplit

import grpc
from agent_framework_durabletask import DurableAIAgentOrchestrationContext, DurableAIAgentWorker
from azure.core.exceptions import AzureError
from azure.cosmos import CosmosClient
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient
from durabletask import task
from durabletask.azuremanaged.client import DurableTaskSchedulerClient
from durabletask.azuremanaged.worker import DurableTaskSchedulerWorker
from durabletask.internal.orchestrator_service_pb2 import OrchestrationIdReusePolicy
from opentelemetry import trace

from .activities import Activities
from .azure_agents import make_agent
from .azure_store import CosmosStore
from .domain import AGENTS, fixture
from .settings import Settings, required
from .state import Conflict, NotFound, RunState, StaleOwner, run_id
from .workflow import Activity, AgentCall, Parallel, Retry, Wait, batch, review

LOG = logging.getLogger("credit_review")
TRACER = trace.get_tracer("credit_review")
APPROVAL = "ApprovalDecision"
STATUS_PROBE = "wgcr-health-probe-not-a-run"
# DTS Python 1.13 accepts the protocol message; no existing status may be replaced.
DEDUPE = OrchestrationIdReusePolicy()
ACTIVITY_RETRY = task.RetryPolicy(first_retry_interval=timedelta(seconds=5),
    max_number_of_attempts=20, backoff_coefficient=1.5, max_retry_interval=timedelta(seconds=30),
    retry_timeout=timedelta(minutes=10))


def state_for(settings, credential):
    cosmos = CosmosClient(settings.cosmos, credential, preferred_locations=[settings.location])
    container = cosmos.get_database_client(settings.database).get_container_client(settings.container)
    return RunState(CosmosStore(container), settings.region, settings.epoch, socket.gethostname())


def scheduler_args(settings, credential):
    parsed = urlsplit(settings.dts)
    return {"host_address": parsed.netloc if parsed.port else parsed.netloc + ":443",
            "taskhub": settings.taskhub, "token_credential": credential}


def execute(ctx, workflow, *, payload):
    context = DurableAIAgentOrchestrationContext(ctx, entity_version=2)
    events = {}
    result = None
    while True:
        try:
            step = workflow.send(result)
        except StopIteration as done:
            return done.value
        if isinstance(step, Activity):
            result = yield ctx.call_activity("credit_activity", input={"name": step.name, "args": step.args},
                                             retry_policy=ACTIVITY_RETRY)
        elif isinstance(step, AgentCall):
            agent = context.get_agent(step.name)
            session = agent.create_session()
            try:
                response = yield agent.run(messages=json.dumps(step.inputs, sort_keys=True), session=session)
                result = response.text
            except task.TaskFailedError:
                if not ctx.is_replaying:
                    LOG.warning("Agent step failed: instance=%s step=%s agent=%s",
                                ctx.instance_id, step.step, step.name)
                result = None
        elif isinstance(step, Parallel):
            jobs = [ctx.call_sub_orchestrator("review_obligor", input={**payload, "number": number},
                                             instance_id=f"{payload['key']}:o{number:02}")
                    for number in step.obligors]
            result = yield task.when_all(jobs)
        elif isinstance(step, Retry):
            yield ctx.create_timer(timedelta(seconds=step.seconds))
            result = None
        elif isinstance(step, Wait):
            event = events.get(step.obligor)
            if event is None:
                event = events[step.obligor] = ctx.wait_for_external_event(APPROVAL)
            # Cosmos stores the decision first; periodic checks recover missed wakeups.
            remaining = max(1, int(step.deadline - ctx.current_utc_datetime.timestamp()))
            timer = ctx.create_timer(timedelta(seconds=min(remaining, 15)))
            winner = yield task.when_any([event, timer])
            if winner is event:
                timer.cancel()
                events.pop(step.obligor)
            result = None
        else:
            raise TypeError(f"Unexpected workflow step: {step!r}")


def credit_batch(ctx, payload):
    return (yield from execute(ctx, batch(payload["key"], payload["options"]), payload=payload))


def review_obligor(ctx, payload):
    return (yield from execute(ctx, review(payload["key"], payload["number"], payload["options"]),
                               payload=payload))


def worker(region):
    settings = Settings.load(region)
    logging.basicConfig(level=logging.INFO)
    connection = os.getenv(f"APPLICATIONINSIGHTS_CONNECTION_STRING_{region.upper()}")
    if connection:
        from azure.monitor.opentelemetry import configure_azure_monitor
        from opentelemetry.sdk.resources import Resource

        configure_azure_monitor(connection_string=connection, resource=Resource.create({
            "service.name": "credit-review-worker", "cloud.region": settings.location,
        }))
    with DefaultAzureCredential() as credential:
        state = state_for(settings, credential)
        blobs = BlobServiceClient(settings.storage, credential).get_container_client("obligors")

        def load(number):
            expected = fixture(number)
            actual = json.loads(blobs.download_blob(f"{expected['id']}.json").readall())
            if actual != expected:
                raise ValueError("Blob must match the repository's synthetic fixture")
            return actual

        activities = Activities(state, loader=load)

        def credit_activity(_ctx, payload):
            args, name = payload["args"], payload["name"]
            step = args.get("step", {"load": "S1", "spread": "S2", "memo": "S6",
                                    "request": "S7", "outcome": "S7", "summary": "S8"}.get(name, name))
            with TRACER.start_as_current_span(f"credit_review.{name}", attributes={
                "wgcr.run_id": args["key"], "wgcr.obligor_id": args.get("obligor", "batch"),
                "wgcr.step": step, "cloud.region": settings.location, "wgcr.fencing_token": settings.epoch,
            }):
                try:
                    result = activities.execute(name, args)
                except StaleOwner:
                    LOG.warning("StaleOwner run=%s region=%s epoch=%s operation=%s",
                                args["key"], region, settings.epoch, name)
                    raise
            LOG.info("completed run=%s obligor=%s region=%s epoch=%s operation=%s step=%s",
                     args["key"], args.get("obligor", "batch"), region, settings.epoch, name, step)
            return result

        stop = Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        with DurableTaskSchedulerWorker(**scheduler_args(settings, credential)) as host:
            agents = DurableAIAgentWorker(host)
            for name in AGENTS:
                agents.add_agent(make_agent(settings, name))
            host.add_activity(credit_activity)
            host.add_orchestrator(credit_batch)
            host.add_orchestrator(review_obligor)
            host.start()
            stop.wait()


def serve(region, host, port, *, hosted=False):
    settings = Settings.load(region, hosted=hosted)
    user_token, approver_token = required("API_TOKEN"), required("APPROVAL_TOKEN")
    if min(len(user_token), len(approver_token)) < 24 or user_token == approver_token:
        raise ValueError("Use two distinct API and approval tokens of at least 24 characters")
    logging.basicConfig(level=logging.INFO)
    with DefaultAzureCredential() as credential:
        state = state_for(settings, credential)
        if hosted:
            handler = api_handler(settings, state, None, user_token, approver_token)
            with ThreadingHTTPServer((host, port), handler) as server:
                server.serve_forever()
        else:
            with DurableTaskSchedulerClient(**scheduler_args(settings, credential)) as scheduler:
                handler = api_handler(settings, state, scheduler, user_token, approver_token)
                with ThreadingHTTPServer((host, port), handler) as server:
                    server.serve_forever()


def api_handler(settings, state, scheduler, user_token, approver_token):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, payload):
            data = json.dumps(payload, allow_nan=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.dispatch("GET")

        def do_POST(self):
            self.dispatch("POST")

        def dispatch(self, method):
            path = urlsplit(self.path).path.strip("/").split("/")
            approval = len(path) == 4 and path[2] == "approvals"
            try:
                if method == "GET" and path == ["healthz"]:
                    if not settings.admit:
                        return self.reply(503, {"error": "Regional admission is disabled"})
                    if scheduler is not None:
                        scheduler.get_orchestration_state(STATUS_PROBE, fetch_payloads=False)
                    return self.reply(200, {"region": settings.region})
                token = approver_token if approval else user_token
                presented = self.headers.get("Authorization", "")
                if not hmac.compare_digest(presented.encode(), f"Bearer {token}".encode()):
                    return self.reply(401, {"error": "Unauthorized"})
                if len(path) < 2 or path[0] != "runs":
                    raise NotFound("Route")
                key = run_id(path[1])
                if method == "POST" and approval and path[3] in ("o05", "o09"):
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 1 <= size <= 4096:
                        raise ValueError("Expected a JSON approval decision up to 4 KiB")
                    decision = json.loads(self.rfile.read(size))
                    if not isinstance(decision, dict) or set(decision) != {"decision"}:
                        raise ValueError('Expected {"decision":"approved" or "rejected"}')
                    accepted = state.approve(key, path[3], decision["decision"], int(time.time()))
                    if scheduler is not None:
                        try:
                            scheduler.raise_orchestration_event(f"{key}:{path[3]}", APPROVAL)
                        except grpc.RpcError as error:
                            LOG.warning("Approval intent durable, scheduler wake deferred: run=%s code=%s",
                                        key, error.code())
                    return self.reply(202, {"accepted": accepted, "persisted": True})
                if len(path) != 2:
                    raise NotFound("Route")
                if method == "GET":
                    current = scheduler.get_orchestration_state(key, fetch_payloads=False) if scheduler else None
                    business = {k: v for k, v in state.store.read(key).items() if not k.startswith("_")}
                    return self.reply(200, {**business, "dtsStatus": current.runtime_status.name if current else None})
                if not settings.admit:
                    return self.reply(503, {"error": "Regional admission is disabled"})
                if scheduler is None:
                    return self.reply(405, {"error": "Start hosted runs through the Responses endpoint"})
                existing = scheduler.get_orchestration_state(key, fetch_payloads=False)
                if existing:
                    return self.reply(200, {"runId": key, "dtsStatus": existing.runtime_status.name})
                try:
                    defaults = state.store.read(key)["options"]
                except NotFound:
                    defaults = settings.defaults
                state.start(key, defaults)
                try:
                    scheduler.schedule_new_orchestration(credit_batch, instance_id=key,
                        input={"key": key, "options": defaults}, reuse_id_policy=DEDUPE)
                except grpc.RpcError as error:
                    if error.code() != grpc.StatusCode.ALREADY_EXISTS:
                        raise
                return self.reply(202, {"runId": key})
            except NotFound:
                return self.reply(404, {"error": "Not found"})
            except Conflict as error:
                return self.reply(409, {"error": str(error)})
            except ValueError as error:
                return self.reply(400, {"error": str(error)})
            except (AzureError, grpc.RpcError):
                LOG.exception("Regional backend unavailable")
                return self.reply(503, {"error": "Regional backend unavailable; retry with the same run ID"})
    return Handler
