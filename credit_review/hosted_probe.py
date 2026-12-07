"""Model-free hosted recovery probe; this is not the full credit-review workflow."""

import asyncio

from agent_framework import Executor, WorkflowBuilder, WorkflowContext, handler
from agent_framework_foundry_hosting import (
    CheckpointStoreProvider,
    HostedResponseRequest,
    ResponsesHostServer,
    WorkflowTurn,
)
from azure.ai.agentserver.core.tasks import set_resilient_tasks_enabled
from azure.ai.agentserver.responses import ResponsesServerOptions
from pydantic import BaseModel, Field

from .domain import fixture, policy_flags, spread
from .state import run_id


class ProbeRequest(BaseModel):
    run_id: str
    delay_seconds: int = Field(default=5, ge=0, le=60)


class Begin(Executor):
    def __init__(self):
        super().__init__(id="begin")

    @handler
    async def begin(self, request: ProbeRequest, ctx: WorkflowContext[int, str]) -> None:
        run_id(request.run_id)
        ctx.set_state("run_id", request.run_id)
        ctx.set_state("delay", request.delay_seconds)
        await ctx.send_message(1)


class Review(Executor):
    def __init__(self):
        super().__init__(id="review")

    @handler
    async def review(self, number: int, ctx: WorkflowContext[int, str]) -> None:
        await asyncio.sleep(ctx.get_state("delay"))
        item = fixture(number)
        flags = policy_flags(item, spread(item))
        await ctx.yield_output(
            f"{ctx.get_state('run_id')} {item['id']} breach={flags['breach']} exception={flags['exception']}"
        )
        if number < 12:
            await ctx.send_message(number + 1, target_id=self.id)


def build_workflow(_request: HostedResponseRequest):
    begin, review = Begin(), Review()
    return (WorkflowBuilder(name="credit-review-hosted-probe-v1", start_executor=begin)
            .add_edge(begin, review)
            .add_edge(review, review)
            .build())


async def parse_response(request: HostedResponseRequest) -> WorkflowTurn[ProbeRequest]:
    return WorkflowTurn(input=ProbeRequest.model_validate_json(await request.get_input_text() or ""))


def main():
    set_resilient_tasks_enabled(True)
    ResponsesHostServer(
        workflow=build_workflow,
        parse_response=parse_response,
        checkpoint_store_provider=CheckpointStoreProvider(
            allowed_checkpoint_types=[f"{ProbeRequest.__module__}:{ProbeRequest.__qualname__}"],
        ),
        options=ResponsesServerOptions(resilient_background=True),
    ).run()


if __name__ == "__main__":
    main()
