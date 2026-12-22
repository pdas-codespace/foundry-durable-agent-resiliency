"""Foundry-hosted native credit workflow; business writes remain in Cosmos."""

import asyncio
import json
import logging
import os
import time

from agent_framework import Executor, MiddlewareFailure, WorkflowBuilder, WorkflowContext, handler
from agent_framework_foundry_hosting import (
    CheckpointStoreProvider,
    HostedResponseRequest,
    ResponsesHostServer,
    WorkflowTurn,
)
from azure.ai.agentserver.core.tasks import set_resilient_tasks_enabled
from azure.ai.agentserver.responses import ResponsesServerOptions
from azure.core.exceptions import AzureError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient
from dotenv import load_dotenv
from openai import OpenAIError
from pydantic import BaseModel

from .activities import Activities
from .azure_agents import make_agent
from .azure_runtime import state_for
from .domain import AGENTS, fixture
from .hosted_engine import advance, initial
from .settings import Settings
from .workflow import Activity, AgentCall, Retry, Wait

LOG = logging.getLogger("credit_review.hosted")


class CreditRequest(BaseModel):
    run_id: str


class Runtime:
    def __init__(self, settings):
        self.settings = settings
        self.credential = DefaultAzureCredential()
        self.state = state_for(settings, self.credential)
        blobs = BlobServiceClient(settings.storage, self.credential).get_container_client("obligors")

        def load(number):
            expected = fixture(number)
            actual = json.loads(blobs.download_blob(f"{expected['id']}.json").readall())
            if actual != expected:
                raise ValueError("Blob must match the repository's synthetic fixture")
            return actual

        self.activities = Activities(self.state, loader=load)
        self.agents = {name: make_agent(settings, name) for name in AGENTS}

    async def execute(self, op):
        if isinstance(op, Activity):
            return await asyncio.to_thread(self.activities.execute, op.name, op.args)
        if isinstance(op, AgentCall):
            agent = self.agents[op.name]
            try:
                response = await agent.run(json.dumps(op.inputs, sort_keys=True), session=agent.create_session())
                return response.text
            except (AzureError, MiddlewareFailure, OpenAIError, TimeoutError):
                LOG.warning("Hosted agent call failed: agent=%s step=%s", op.name, op.step, exc_info=True)
                return None
        if isinstance(op, Retry):
            await asyncio.sleep(op.seconds)
            return None
        if isinstance(op, Wait):
            await asyncio.sleep(max(1, min(15, int(op.deadline - time.time()))))
            return None
        raise TypeError(f"Unexpected hosted workflow operation: {op!r}")


class Begin(Executor):
    def __init__(self, runtime):
        super().__init__(id="credit-begin")
        self.runtime = runtime

    @handler
    async def begin(self, request: CreditRequest, ctx: WorkflowContext[int, str]) -> None:
        progress = initial(request.run_id, self.runtime.settings.defaults)
        await asyncio.to_thread(self.runtime.state.start, progress["runId"], progress["options"])
        ctx.set_state("credit_progress", progress)
        await ctx.send_message(0)


class Step(Executor):
    def __init__(self, runtime):
        super().__init__(id="credit-step")
        self.runtime = runtime

    @handler
    async def step(self, sequence: int, ctx: WorkflowContext[int, str]) -> None:
        progress, event = await advance(ctx.get_state("credit_progress"), self.runtime.execute)
        ctx.set_state("credit_progress", progress)
        await ctx.yield_output(json.dumps(event, sort_keys=True))
        if event["kind"] != "completed":
            await ctx.send_message(sequence + 1, target_id=self.id)


def build_workflow(runtime):
    def build(_request: HostedResponseRequest):
        begin, step = Begin(runtime), Step(runtime)
        return (WorkflowBuilder(name="credit-review-hosted-v1", start_executor=begin)
                .add_edge(begin, step)
                .add_edge(step, step)
                .build())
    return build


async def parse_response(request: HostedResponseRequest) -> WorkflowTurn[CreditRequest]:
    return WorkflowTurn(input=CreditRequest.model_validate_json(await request.get_input_text() or ""))


def main():
    load_dotenv()
    region = os.getenv("HOSTED_REGION", "").strip().lower()
    if region not in ("a", "b"):
        raise ValueError("Set HOSTED_REGION to a or b")
    logging.basicConfig(level=logging.INFO)
    runtime = Runtime(Settings.load(region, hosted=True))
    set_resilient_tasks_enabled(True)
    ResponsesHostServer(
        workflow=build_workflow(runtime),
        parse_response=parse_response,
        checkpoint_store_provider=CheckpointStoreProvider(
            allowed_checkpoint_types=[f"{CreditRequest.__module__}:{CreditRequest.__qualname__}"],
        ),
        options=ResponsesServerOptions(resilient_background=True),
    ).run()


if __name__ == "__main__":
    main()
