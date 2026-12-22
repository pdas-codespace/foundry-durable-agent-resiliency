"""Verify adapter wiring with SDK stubs; these are not SDK integration tests."""

import asyncio
import importlib
import json
import sys
import types
import unittest
from unittest.mock import patch

from credit_review.workflow import AgentCall


class HostedWiringTests(unittest.TestCase):
    def test_native_host_routes_agent_calls_and_enables_recovery(self):
        events = []

        class Executor:
            def __init__(self, id):
                self.id = id

        class Generic:
            def __class_getitem__(cls, _item):
                return cls

        class Builder:
            def __init__(self, **_kwargs):
                pass

            def add_edge(self, *_args):
                return self

            def build(self):
                return self

        class Options:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        class Host(Options):
            def run(self):
                events.append(self)

        names = ("agent_framework", "agent_framework_foundry_hosting", "azure", "azure.ai",
                 "azure.ai.agentserver", "azure.ai.agentserver.core", "azure.ai.agentserver.core.tasks",
                 "azure.ai.agentserver.responses", "azure.core", "azure.core.exceptions",
                 "azure.identity", "azure.storage", "azure.storage.blob", "pydantic", "dotenv", "openai",
                 "credit_review.azure_agents", "credit_review.azure_runtime")
        modules = {name: types.ModuleType(name) for name in names}
        framework = modules["agent_framework"]
        framework.Executor, framework.WorkflowContext, framework.WorkflowBuilder = Executor, Generic, Builder
        framework.handler = lambda fn: fn
        framework.MiddlewareFailure = type("MiddlewareFailure", (Exception,), {})
        hosting = modules["agent_framework_foundry_hosting"]
        hosting.CheckpointStoreProvider = Options
        hosting.HostedResponseRequest = Generic
        hosting.ResponsesHostServer = Host
        hosting.WorkflowTurn = Generic
        modules["azure.ai.agentserver.core.tasks"].set_resilient_tasks_enabled = lambda v: events.append(v)
        modules["azure.ai.agentserver.responses"].ResponsesServerOptions = Options
        modules["azure.core.exceptions"].AzureError = type("AzureError", (Exception,), {})
        modules["azure.identity"].DefaultAzureCredential = object
        modules["azure.storage.blob"].BlobServiceClient = object
        modules["pydantic"].BaseModel = object
        modules["openai"].OpenAIError = type("OpenAIError", (Exception,), {})
        modules["dotenv"].load_dotenv = lambda: None
        modules["credit_review.azure_agents"].make_agent = lambda *_: None
        modules["credit_review.azure_runtime"].state_for = lambda *_: None

        with patch.dict(sys.modules, modules), patch.dict("os.environ", {"HOSTED_REGION": "a"}):
            sys.modules.pop("credit_review.hosted_credit", None)
            host = importlib.import_module("credit_review.hosted_credit")
            self.addCleanup(sys.modules.pop, "credit_review.hosted_credit", None)

            class Agent:
                def create_session(self):
                    return "fresh-session"

                async def run(self, prompt, session):
                    events.append((json.loads(prompt), session))
                    return types.SimpleNamespace(text='{"answer":"ok"}')

            runtime = object.__new__(host.Runtime)
            runtime.agents = {"PolicyAgent": Agent()}
            response = asyncio.run(runtime.execute(AgentCall("PolicyAgent", {"sector": "software"}, "S3")))
            self.assertEqual(response, '{"answer":"ok"}')
            self.assertEqual(events.pop(), ({"sector": "software"}, "fresh-session"))
            with patch.object(host, "Runtime", lambda _settings: object()), patch.object(
                    host.Settings, "load", lambda region, *, hosted: (region, hosted)):
                host.main()
            self.assertIs(events[0], True)
            self.assertTrue(events[1].options.resilient_background)
            self.assertTrue(callable(events[1].workflow))


if __name__ == "__main__":
    unittest.main()
