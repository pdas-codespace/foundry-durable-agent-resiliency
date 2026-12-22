import copy
import tempfile
import unittest
from pathlib import Path

from credit_review.azure_drill import observe, preserved, verify_complete
from credit_review.evidence import snapshot
from credit_review.local import Local, Paused


class AzureDrillTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.driver = Local(Path(directory.name))
        self.driver.start("azure-test", {"pacing": 0, "parallel": 3, "approval_timeout": 1800})

    def finish(self):
        for oid in ("o05", "o09"):
            with self.assertRaises(Paused):
                self.driver.run("azure-test")
            self.driver.approve("azure-test", oid, "approved")
        self.driver.run("azure-test")
        doc = self.driver.business.read("azure-test")
        return {**doc, "dtsStatus": "COMPLETED"}

    def test_completion_and_preserved_commits(self):
        doc = self.finish()
        self.assertEqual(verify_complete(doc)["memos"], 12)
        evidence = snapshot(doc, "completed")
        self.assertFalse(preserved(evidence, evidence)["missingCommitKeys"])
        changed = copy.deepcopy(evidence)
        changed["memoHashes"]["o01"] = "changed"
        with self.assertRaisesRegex(ValueError, "lost or changed"):
            preserved(evidence, changed)

    def test_rejects_missing_extra_and_inconsistent_commits(self):
        doc = self.finish()
        for mutate in (
            lambda d: d["outbox"].pop("azure-test:o01:memo"),
            lambda d: d["outbox"].update({"extra": d["outbox"]["azure-test:o01:memo"]}),
            lambda d: d["memos"]["o01"].update(citations=[]),
            lambda d: d["approvals"]["o05"].update(status="timed_out"),
            lambda d: d["outbox"]["azure-test:o05:approval_outcome"].update(result="timed_out"),
            lambda d: d.update(dtsStatus="RUNNING"),
        ):
            changed = copy.deepcopy(doc)
            mutate(changed)
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                verify_complete(changed)

    def test_wait_owner_does_not_send_approvals(self):
        doc = self.finish()
        calls = []

        def fetch(*args):
            calls.append(args)
            return doc

        self.assertIs(observe("https://example.test", "azure-test", until="owner", region="a",
                              epoch=1, fetch=fetch), doc)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][2], "snapshot")

    def test_auto_approval_only_once_per_polling_session(self):
        final = self.finish()
        pending = copy.deepcopy(final)
        pending["status"] = "running"
        pending["dtsStatus"] = "RUNNING"
        pending["approvals"]["o05"]["status"] = "pending"
        docs = iter((pending, pending, final))
        approvals = []

        def fetch(base, key, action, *decision):
            if action == "approve":
                approvals.append(decision)
                return {"persisted": True}
            return next(docs)

        observe("https://example.test", "azure-test", until="completed", approve=True, fetch=fetch,
                sleep=lambda _: None)
        self.assertEqual(approvals, [("o05", "approved")])

    def test_timeout_failure_and_wrong_id_are_explicit(self):
        doc = self.finish()
        with self.assertRaises(TimeoutError):
            observe("https://example.test", "azure-test", until="owner", region="b", epoch=2,
                    timeout=1, fetch=lambda *_: doc, clock=iter((0, 2)).__next__)
        for change in ({"dtsStatus": "FAILED"}, {"runId": "other"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                observe("https://example.test", "azure-test", until="completed",
                        fetch=lambda *_: {**doc, **change})


if __name__ == "__main__":
    unittest.main()
