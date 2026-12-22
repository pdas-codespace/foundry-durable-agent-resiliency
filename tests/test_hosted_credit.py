import asyncio
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from credit_review.activities import Activities, options
from credit_review.domain import mock_agent
from credit_review.hosted_engine import advance, initial
from credit_review.state import RunState, SqliteStore, StaleOwner
from credit_review.workflow import Activity, AgentCall, Retry, Wait


class CrashAfterCommit(RuntimeError):
    pass


class SimulatedRuntime:
    def __init__(self, path, region="a", epoch=1):
        self.store = SqliteStore(path)
        self.state = RunState(self.store, region, epoch, f"test-{region}")
        self.now = 100
        self.activities = Activities(self.state, clock=lambda: self.now, sleep=lambda _: None)
        self.calls = Counter()
        self.crash_memo = False

    async def execute(self, op):
        if isinstance(op, Activity):
            result = self.activities.execute(op.name, op.args)
            if self.crash_memo and op.name == "memo" and op.args["obligor"] == "o01":
                self.crash_memo = False
                raise CrashAfterCommit()
            return result
        if isinstance(op, AgentCall):
            self.calls[op.name] += 1
            return json.dumps(mock_agent(op.name, op.inputs))
        if isinstance(op, (Retry, Wait)):
            return None
        raise AssertionError(f"Unexpected operation: {op}")


class HostedCreditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "business.sqlite"
        self.runtime = SimulatedRuntime(self.path)
        self.opts = options(pacing=0, parallel=3)
        self.runtime.state.start("hosted", self.opts)
        self.progress = initial("hosted", self.opts)

    async def finish(self, runtime, progress):
        for _ in range(500):
            current = runtime.store.read("hosted")
            for oid, approval in current["approvals"].items():
                if approval["status"] == "pending" and "intent" not in approval:
                    runtime.state.approve("hosted", oid, "approved", max(101, runtime.now))
            progress, event = await advance(progress, runtime.execute)
            progress = json.loads(json.dumps(progress))
            if event["kind"] == "completed":
                return progress, event
        self.fail("Hosted workflow did not complete")

    async def test_hosted_full_workflow_and_approval_wait(self):
        waits = 0
        for _ in range(200):
            self.progress, event = await advance(self.progress, self.runtime.execute)
            if event["step"] == "Wait":
                waits += 1
                if waits == 2:
                    break
        self.assertEqual(waits, 2)
        self.assertEqual(self.runtime.store.read("hosted")["approvals"]["o05"]["status"], "pending")
        self.runtime.state.approve("hosted", "o05", "approved", 101)
        _, event = await self.finish(self.runtime, self.progress)
        state = self.runtime.store.read("hosted")
        self.assertEqual(event["result"], {"runId": "hosted", "reviewed": 12})
        self.assertEqual(state["status"], "completed")
        self.assertEqual(len(state["memos"]), 12)
        self.assertEqual({k: v["status"] for k, v in state["approvals"].items()},
                         {"o05": "approved", "o09": "approved"})
        self.assertEqual(Counter(item["kind"] for item in state["outbox"].values()),
                         {"memo": 12, "approval_request": 2, "approval_outcome": 2, "summary": 1})
        self.assertEqual(self.runtime.calls,
                         {"PolicyAgent": 12, "MarketIntelAgent": 12, "RiskRaterAgent": 12, "MemoWriterAgent": 13})

    async def test_recovery_after_committed_memo_reuses_business_write(self):
        self.runtime.crash_memo = True
        for _ in range(100):
            before = self.progress
            try:
                self.progress, _ = await advance(self.progress, self.runtime.execute)
            except CrashAfterCommit:
                break
        else:
            self.fail("Expected crash after first memo commit")
        original = self.runtime.store.read("hosted")["outbox"]["hosted:o01:memo"]
        counts = self.runtime.calls.copy()
        resumed, _ = await advance(before, self.runtime.execute)
        self.assertEqual(self.runtime.store.read("hosted")["outbox"]["hosted:o01:memo"], original)
        self.assertEqual(self.runtime.calls, counts)
        await self.finish(self.runtime, resumed)

    async def test_approval_timeout_is_not_approval(self):
        for _ in range(100):
            self.progress, _ = await advance(self.progress, self.runtime.execute)
            approval = self.runtime.store.read("hosted")["approvals"].get("o05")
            if approval:
                self.runtime.now = approval["deadline"]
                break
        else:
            self.fail("Approval was not requested")
        for _ in range(10):
            self.progress, _ = await advance(self.progress, self.runtime.execute)
            if self.runtime.store.read("hosted")["approvals"]["o05"]["status"] == "timed_out":
                break
        else:
            self.fail("Expired approval did not time out")
        await self.finish(self.runtime, self.progress)
        self.assertEqual(self.runtime.store.read("hosted")["approvals"]["o05"]["status"], "timed_out")

    async def test_invalid_agent_output_exhausts_retry_without_committing_memo(self):
        attempts = 0

        async def execute(op):
            nonlocal attempts
            if isinstance(op, AgentCall) and op.name == "PolicyAgent":
                attempts += 1
                return "{}"
            return await self.runtime.execute(op)

        with self.assertRaisesRegex(RuntimeError, "S3 PolicyAgent failed after 12 attempts"):
            for _ in range(100):
                self.progress, _ = await advance(self.progress, execute)
        self.assertEqual(attempts, 12)
        self.assertEqual(self.runtime.store.read("hosted")["memos"], {})

    async def test_new_regional_workflow_restarts_and_fences_old_owner(self):
        for _ in range(40):
            self.progress, _ = await advance(self.progress, self.runtime.execute)
            if "o01" in self.runtime.store.read("hosted")["memos"]:
                break
        original = self.runtime.store.read("hosted")["outbox"]["hosted:o01:memo"]
        other = SimulatedRuntime(self.path, "b", 2)
        other.state.start("hosted", self.opts)
        with self.assertRaises(StaleOwner):
            self.runtime.state.checkpoint("hosted", "o01", "S3")
        await self.finish(other, initial("hosted", self.opts))
        self.assertEqual(other.store.read("hosted")["outbox"]["hosted:o01:memo"], original)
        self.assertEqual(other.calls["PolicyAgent"], 12)


if __name__ == "__main__":
    unittest.main()
