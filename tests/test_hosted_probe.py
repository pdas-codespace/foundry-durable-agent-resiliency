"""Exercise probe logic with SDK stubs, not hosted recovery."""

import asyncio
import importlib
import json
import sys
import types
import unittest
from unittest.mock import patch


class HostedProbeTests(unittest.TestCase):
    def test_probe_walks_twelve_fixtures_and_opts_in(self):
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

        class Model:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

            @classmethod
            def model_validate_json(cls, value):
                return cls(**json.loads(value))

        class Turn(Generic):
            def __init__(self, input):
                self.input = input

        class Options:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        class Host(Options):
            def run(self):
                events.append(self)

        modules = {}
        for name in ("agent_framework", "agent_framework_foundry_hosting", "azure",
                     "azure.ai", "azure.ai.agentserver", "azure.ai.agentserver.core",
                     "azure.ai.agentserver.core.tasks", "azure.ai.agentserver.responses", "pydantic"):
            modules[name] = types.ModuleType(name)
        framework = modules["agent_framework"]
        framework.Executor, framework.WorkflowContext, framework.WorkflowBuilder = Executor, Generic, Builder
        framework.handler = lambda fn: fn
        hosting = modules["agent_framework_foundry_hosting"]
        hosting.CheckpointStoreProvider = Options
        hosting.HostedResponseRequest = Generic
        hosting.ResponsesHostServer = Host
        hosting.WorkflowTurn = Turn
        modules["azure.ai.agentserver.core.tasks"].set_resilient_tasks_enabled = (
            lambda value: events.append(value))
        modules["azure.ai.agentserver.responses"].ResponsesServerOptions = Options
        modules["pydantic"].BaseModel = Model
        modules["pydantic"].Field = lambda default, **_kwargs: default

        class Context:
            def __init__(self):
                self.state, self.messages, self.outputs = {}, [], []

            def set_state(self, key, value):
                self.state[key] = value

            def get_state(self, key):
                return self.state[key]

            async def send_message(self, message, **_kwargs):
                self.messages.append(message)

            async def yield_output(self, output):
                self.outputs.append(output)

        with patch.dict(sys.modules, modules):
            sys.modules.pop("credit_review.hosted_probe", None)
            probe = importlib.import_module("credit_review.hosted_probe")
            self.addCleanup(sys.modules.pop, "credit_review.hosted_probe", None)

            async def exercise():
                ctx = Context()
                await probe.Begin().begin(probe.ProbeRequest(run_id="probe", delay_seconds=0), ctx)
                review = probe.Review()
                while ctx.messages:
                    await review.review(ctx.messages.pop(0), ctx)
                return ctx.outputs

            outputs = asyncio.run(exercise())
            self.assertEqual(len(outputs), 12)
            self.assertIn("probe o01", outputs[0])
            self.assertIn("probe o12", outputs[-1])
            probe.main()
            self.assertIs(events[0], True)
            self.assertTrue(events[1].options.resilient_background)


if __name__ == "__main__":
    unittest.main()
