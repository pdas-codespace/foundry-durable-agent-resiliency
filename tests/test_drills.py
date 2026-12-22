import tempfile
import unittest
from collections import Counter
from pathlib import Path

from credit_review.activities import options
from credit_review.domain import fixture, policy_flags, spread
from credit_review.local import Local, Paused
from credit_review.state import Conflict, StaleOwner


class InjectedCrash(RuntimeError):
    pass


def stop_at(target, step, phase="before"):
    def fault(actor, op, point):
        if actor == target and getattr(op, "step", getattr(op, "name", None)) == step and point == phase:
            raise InjectedCrash(f"{actor} {step} {phase}")
    return fault


class Drills(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.a = Local(self.path)
        self.b = Local(self.path, "b", 2)
        self.a.start("drill", options(0))

    def advance_to_approval(self, driver, obligor):
        with self.assertRaisesRegex(Paused, obligor):
            driver.run("drill")

    def finish(self, driver):
        for oid in ("o05", "o09"):
            self.advance_to_approval(driver, oid)
            driver.approve("drill", oid, "approved")
        self.assertEqual(driver.run("drill"), {"runId": "drill", "reviewed": 12})
        state = driver.business.read("drill")
        self.assertEqual(len(state["memos"]), 12)
        self.assertEqual(set(state["approvals"]), {"o05", "o09"})
        self.assertEqual(Counter(row["kind"] for row in state["outbox"].values()),
                         {"memo": 12, "approval_request": 2, "approval_outcome": 2, "summary": 1})
        self.assertEqual(state["status"], "completed")
        self.assertTrue(all(memo["citations"] for memo in state["memos"].values()))
        return state

    def test_t0_baseline_both_regions(self):
        flags = [policy_flags(fixture(n), spread(fixture(n))) for n in range(1, 13)]
        self.assertEqual(sum(flag["breach"] for flag in flags), 3)
        self.assertEqual(sum(flag["exception"] for flag in flags), 1)
        baseline = self.finish(self.a)
        self.b.start("baseline-b", options(0))
        for oid in ("o05", "o09"):
            with self.assertRaisesRegex(Paused, oid):
                self.b.run("baseline-b")
            self.b.approve("baseline-b", oid, "approved")
        self.b.run("baseline-b")
        self.assertEqual(self.b.business.read("baseline-b")["memos"], baseline["memos"])

    def test_t1_restarted_worker_never_replays_completed_actions(self):
        with self.assertRaises(InjectedCrash):
            self.a.run("drill", fault=stop_at("o05", "S4"))
        restarted = Local(self.path)
        self.finish(restarted)
        executions = restarted.history.read("drill")["executions"]
        self.assertEqual(len({entry["entry"] for entry in executions}), len(executions))

    def test_t2_t8_takeover_and_failback_keep_checkpoints_and_memos(self):
        with self.assertRaises(InjectedCrash):
            self.a.run("drill", fault=stop_at("o06", "S4"))
        before = self.a.business.read("drill")["memos"]
        self.advance_to_approval(self.b, "o05")
        self.b.approve("drill", "o05", "approved")
        self.advance_to_approval(self.b, "o09")
        returned = Local(self.path, "a", 3)
        returned.approve("drill", "o09", "approved")
        returned.run("drill")
        state = returned.business.read("drill")
        self.assertEqual(state["ownership"], [{"region": "a", "epoch": 1},
                                              {"region": "b", "epoch": 2}, {"region": "a", "epoch": 3}])
        self.assertEqual({k: state["memos"][k] for k in before}, before)
        executions = returned.history.read("drill")["executions"]
        self.assertEqual(len({entry["entry"] for entry in executions}), len(executions))

    def test_t3_t7_lost_memo_checkpoint_fences_zombie_and_reuses_commit(self):
        self.advance_to_approval(self.a, "o05")
        before_history = self.a.history.read("drill")["entries"]
        self.assertEqual([e["action"] for e in list(before_history.values())[-2:]], ["S6", "memo"])
        self.a.lose_latest("drill", 2)
        self.assertEqual(len(self.a.history.read("drill")["entries"]), len(before_history) - 2)
        before = self.a.business.read("drill")["outbox"]["drill:o06:memo"]
        result = self.finish(self.b)
        self.assertEqual(result["outbox"]["drill:o06:memo"], before)
        with self.assertRaises(StaleOwner):
            self.a.state.memo("drill", "o06", {"text": "zombie"}, 100)
        with self.assertRaises(StaleOwner):
            Local(self.path, "a", 2).run("drill")
        attempts = [e["region"] for e in self.b.history.read("drill")["executions"]
                    if e["actor"] == "o06" and e["action"] == "memo"]
        self.assertEqual(attempts, ["a", "b"])

    def test_t4_t5_policy_failure_requires_operator_takeover(self):
        for run in ("toolbox", "search"):
            with self.subTest(run=run):
                self.a.start(run, options(0))

                def dependency_unavailable(actor, op, point):
                    stop_at("o06", "S3")(actor, op, point)

                with self.assertRaises(InjectedCrash):
                    self.a.run(run, fault=dependency_unavailable)
                self.assertEqual(self.a.business.read(run)["ownerRegion"], "a")
                self.assertNotIn("S3", self.a.business.read(run)["watermark"]["o06"])
                self.assertEqual(self.a.business.read(run)["watermark"]["o05"]["S4"], "a")
                with self.assertRaises(Paused):
                    self.b.run(run)
                self.assertEqual(self.b.business.read(run)["watermark"]["o06"]["S3"], "b")

    def test_t6_duplicate_approval_received_before_promotion(self):
        self.advance_to_approval(self.a, "o05")
        self.a.approve("drill", "o05", "approved")
        self.advance_to_approval(self.a, "o09")
        self.assertTrue(self.a.approve("drill", "o09", "approved"))
        self.b.run("drill")
        self.assertFalse(self.b.approve("drill", "o09", "approved"))
        with self.assertRaises(Conflict):
            self.b.approve("drill", "o09", "rejected")
        outbox = self.b.business.read("drill")["outbox"]
        self.assertEqual(outbox["drill:o09:approval_outcome"]["committedBy"]["region"], "b")
        self.assertEqual(outbox["drill:o09:approval"]["committedBy"]["region"], "a")

    def test_expiry_never_counts_as_approval(self):
        self.advance_to_approval(self.a, "o05")
        self.a.approve("drill", "o05", "approved")
        self.advance_to_approval(self.b, "o09")
        self.b.advance("drill", 1800)
        with self.assertRaises(Conflict):
            self.b.approve("drill", "o09", "approved")
        self.b.run("drill")
        approvals = self.b.business.read("drill")["approvals"]
        self.assertEqual({k: v["status"] for k, v in approvals.items()},
                         {"o05": "approved", "o09": "timed_out"})

    def test_unacknowledged_commit_is_not_written_twice(self):
        with self.assertRaises(InjectedCrash):
            self.a.run("drill", fault=stop_at("o06", "memo", "after"))
        before = self.a.business.read("drill")["outbox"]["drill:o06:memo"]
        self.assertEqual(self.finish(self.b)["outbox"]["drill:o06:memo"], before)


if __name__ == "__main__":
    unittest.main()
