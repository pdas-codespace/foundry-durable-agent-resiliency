import importlib
import json
import sys
import tempfile
import threading
import types
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from credit_review.activities import options
from credit_review.state import RunState, SqliteStore


class HostedApiTests(unittest.TestCase):
    def test_ingress_persists_approval_without_scheduler(self):
        names = ("grpc", "agent_framework_durabletask", "azure", "azure.core", "azure.core.exceptions",
                 "azure.cosmos", "azure.identity", "azure.storage", "azure.storage.blob", "durabletask",
                 "durabletask.azuremanaged", "durabletask.azuremanaged.client", "durabletask.azuremanaged.worker",
                 "durabletask.internal", "durabletask.internal.orchestrator_service_pb2",
                 "opentelemetry", "opentelemetry.trace", "credit_review.azure_agents", "credit_review.azure_store")
        modules = {name: types.ModuleType(name) for name in names}
        modules["grpc"].RpcError = type("RpcError", (Exception,), {})
        modules["agent_framework_durabletask"].DurableAIAgentOrchestrationContext = object
        modules["agent_framework_durabletask"].DurableAIAgentWorker = object
        modules["azure.core.exceptions"].AzureError = type("AzureError", (Exception,), {})
        modules["azure.cosmos"].CosmosClient = object
        modules["azure.identity"].DefaultAzureCredential = object
        modules["azure.storage.blob"].BlobServiceClient = object
        modules["durabletask"].task = types.SimpleNamespace(RetryPolicy=lambda **_: None)
        modules["durabletask.azuremanaged.client"].DurableTaskSchedulerClient = object
        modules["durabletask.azuremanaged.worker"].DurableTaskSchedulerWorker = object
        modules["durabletask.internal.orchestrator_service_pb2"].OrchestrationIdReusePolicy = object
        modules["opentelemetry.trace"].get_tracer = lambda _: object()
        modules["opentelemetry"].trace = modules["opentelemetry.trace"]
        modules["credit_review.azure_agents"].make_agent = lambda *_: None
        modules["credit_review.azure_store"].CosmosStore = object

        with patch.dict(sys.modules, modules), tempfile.TemporaryDirectory() as directory:
            sys.modules.pop("credit_review.azure_runtime", None)
            runtime = importlib.import_module("credit_review.azure_runtime")
            self.addCleanup(sys.modules.pop, "credit_review.azure_runtime", None)
            state = RunState(SqliteStore(Path(directory) / "state.sqlite"), "a", 1, "test")
            state.start("hosted", options(0))
            state.request("hosted", "o05", 4_000_000_000, 100)
            settings = types.SimpleNamespace(region="a", admit=True)
            server = ThreadingHTTPServer(("127.0.0.1", 0), runtime.api_handler(
                settings, state, None, "caller-token", "approval-token"))
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            base = f"http://127.0.0.1:{server.server_port}"
            request = Request(f"{base}/runs/hosted/approvals/o05",
                              data=b'{"decision":"approved"}', method="POST",
                              headers={"Authorization": "Bearer approval-token"})
            with urlopen(request) as response:
                self.assertEqual(response.status, 202)
                self.assertTrue(json.load(response)["persisted"])
            self.assertEqual(state.store.read("hosted")["approvals"]["o05"]["intent"], "approved")
            request = Request(f"{base}/runs/hosted", headers={"Authorization": "Bearer caller-token"})
            with urlopen(request) as response:
                self.assertIsNone(json.load(response)["dtsStatus"])
            request = Request(f"{base}/runs/hosted", data=b"", method="POST",
                              headers={"Authorization": "Bearer caller-token"})
            with self.assertRaises(HTTPError) as error:
                urlopen(request)
            self.assertEqual(error.exception.code, 405)


if __name__ == "__main__":
    unittest.main()
