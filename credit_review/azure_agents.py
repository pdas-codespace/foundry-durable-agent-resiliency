"""Foundry agents with request-local, read-only toolbox access."""

import os
import logging
from contextvars import ContextVar

from agent_framework import AgentMiddleware, FunctionMiddleware, MiddlewareFailure
from agent_framework.foundry import FoundryChatClient, FoundryToolbox
from azure.identity.aio import DefaultAzureCredential

from .domain import AGENTS, market_tool_names

_tool_success = ContextVar("credit_review_tool_success", default=None)
LOG = logging.getLogger("credit_review")


class ToolboxRequest(AgentMiddleware):
    def __init__(self, credential, endpoint, permitted):
        self.credential, self.endpoint, self.permitted = credential, endpoint, permitted

    async def process(self, context, call_next):
        succeeded = set()
        token = _tool_success.set(succeeded)
        try:
            async with FoundryToolbox(self.credential, url=self.endpoint, allowed_tools=self.permitted) as toolbox:
                context.tools = [toolbox]
                await call_next()
            if not succeeded:
                raise MiddlewareFailure("No allowed toolbox call succeeded")
        finally:
            _tool_success.reset(token)


class RecordToolSuccess(FunctionMiddleware):
    async def process(self, context, call_next):
        await call_next()
        succeeded = _tool_success.get()
        if succeeded is not None and context.result:
            succeeded.add(context.function.name)
            LOG.info("Tool call succeeded tool=%s", context.function.name)


def make_agent(settings, name):
    credential = DefaultAzureCredential()
    client = FoundryChatClient(project_endpoint=settings.project, model=settings.model, credential=credential)
    middleware = []
    if name in ("PolicyAgent", "MarketIntelAgent"):
        permitted = (["knowledge_base_retrieve", "credit_policy_kb___knowledge_base_retrieve"]
                     if name == "PolicyAgent" else market_tool_names(
                         os.getenv("WEB_INTEL_TOOL_NAME", "web_intel"),
                         os.getenv("ALLOW_BING_COMPARISON") == "1"))
        middleware = [ToolboxRequest(credential, settings.toolbox, permitted), RecordToolSuccess()]
    return client.as_agent(name=name, instructions=AGENTS[name], middleware=middleware,
                           default_options={"store": False, **({"tool_choice": "required"} if middleware else {})})
