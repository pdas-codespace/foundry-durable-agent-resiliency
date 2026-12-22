import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from credit_review import evidence
from credit_review.domain import market_tool_names


def example_state():
    return {
        "runId": "drill", "status": "running", "dtsStatus": "RUNNING",
        "ownerRegion": "a", "fencingToken": 1, "ownership": [{"region": "a", "epoch": 1}],
        "watermark": {"o01": {"S6": "a"}},
        "memos": {"o01": {"text": "private memo"}},
        "approvals": {"o05": {"status": "pending", "intent": "approved"}},
        "outbox": {"drill:o01:memo": {"kind": "memo", "status": "committed",
                   "committedAt": 1, "committedBy": {"region": "a", "worker": "worker", "fencingToken": 1},
                   "result": {"text": "private memo"}}},
        "summary": None,
    }


class EvidenceTests(unittest.TestCase):
    def test_market_tool_transition_requires_an_explicit_allowed_name(self):
        self.assertEqual(market_tool_names("web_intel"), ["web_intel"])
        self.assertEqual(market_tool_names("web_iq_search", True), ["web_iq_search", "web_search_bing"])
        self.assertEqual(market_tool_names("web_search_bing", True), ["web_search_bing"])
        with self.assertRaises(ValueError):
            market_tool_names("../anything")

    def test_snapshot_redacts_content_and_compare_detects_changed_commits(self):
        state = example_state()
        before = evidence.snapshot(state, "before")
        serialized = json.dumps(before)
        self.assertNotIn("private memo", serialized)
        self.assertNotIn("intent", serialized)
        state["memos"]["o01"]["text"] = "different"
        state["outbox"]["drill:o01:memo"]["committedBy"]["region"] = "b"
        result = evidence.compare(before, evidence.snapshot(state, "after"))
        self.assertEqual(result["changedMemoIds"], ["o01"])
        self.assertEqual(result["changedCommitKeys"], ["drill:o01:memo"])
        with self.assertRaises(ValueError):
            evidence.compare(before, {**before, "runId": "other"})

    def test_live_requires_opt_in_and_disallows_nonlocal_cleartext(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            evidence.main(["start", "--base", "http://localhost:9000", "--run-id", "drill"])
        with self.assertRaises(ValueError):
            evidence.api_base("http://example.com")
        with self.assertRaises(ValueError):
            evidence.api_base("https://example.com/path")

    def test_live_snapshot_and_approval_through_loopback(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.command, self.path, self.headers["Authorization"]))
                body = json.dumps(example_state()).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                seen.append((self.command, self.path, self.headers["Authorization"]))
                body = self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(202)
                self.end_headers()
                self.wfile.write(json.dumps({"accepted": json.loads(body)["decision"]}).encode())

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"API_TOKEN": "caller-secret", "APPROVAL_TOKEN": "officer-secret"}):
            output = Path(directory) / "before.json"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(evidence.main(["snapshot", "--live", "--base", base, "--run-id", "drill",
                                                "--label", "before", "--output", str(output)]), 0)
                self.assertEqual(evidence.main(["approve", "--live", "--base", base, "--run-id", "drill",
                                                "--obligor", "o05", "--decision", "approved"]), 0)
            self.assertNotIn("secret", output.read_text(encoding="utf-8"))
        self.assertEqual(seen, [("GET", "/runs/drill", "Bearer caller-secret"),
                                ("POST", "/runs/drill/approvals/o05", "Bearer officer-secret")])


if __name__ == "__main__":
    unittest.main()
