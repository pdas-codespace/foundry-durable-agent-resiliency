"""Shared run state, authority checks and atomic side effects."""

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


class Conflict(RuntimeError):
    pass


class StaleOwner(Conflict):
    pass


class NotFound(LookupError):
    pass


def run_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
        raise ValueError("Run ID must have 1-64 ASCII letters, digits, hyphens or underscores")
    return value


class SqliteStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")

    def connect(self):
        return sqlite3.connect(self.path, timeout=15)

    def read(self, key):
        db = self.connect()
        try:
            row = db.execute("SELECT payload FROM runs WHERE id=?", (key,)).fetchone()
            if not row:
                raise NotFound(key)
            return json.loads(row[0])
        finally:
            db.close()

    def change(self, key, mutate, *, create=False):
        db = self.connect()
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT payload FROM runs WHERE id=?", (key,)).fetchone()
                if row is None and not create:
                    raise NotFound(key)
                doc = json.loads(row[0]) if row else {"id": key, "runId": key}
                result = mutate(doc)
                payload = json.dumps(doc, allow_nan=False, separators=(",", ":"))
                if row is None or payload != row[0]:
                    db.execute("INSERT INTO runs VALUES (?, ?) ON CONFLICT(id) "
                               "DO UPDATE SET payload=excluded.payload", (key, payload))
                return result
        finally:
            db.close()


class RunState:
    def __init__(self, store, region, epoch, worker):
        if region not in ("a", "b") or type(epoch) is not int or epoch < 1:
            raise ValueError("Expected region a/b and a positive operator epoch")
        self.store, self.region, self.epoch, self.worker = store, region, epoch, worker

    def _claim(self, doc):
        prior = doc.get("fencingToken", 0)
        if self.epoch < prior or (self.epoch == prior and self.region != doc["ownerRegion"]):
            raise StaleOwner(f"StaleOwner: region {self.region}, epoch {self.epoch}; current epoch {prior}")
        if self.epoch > prior:
            doc.update(ownerRegion=self.region, fencingToken=self.epoch)
            doc["ownership"].append({"region": self.region, "epoch": self.epoch})

    def start(self, key, options):
        def apply(doc):
            if "options" in doc and doc["options"] != options:
                raise Conflict("Run ID already exists with different options")
            if "options" not in doc:
                doc.update(options=options, status="running", ownership=[], watermark={},
                           outbox={}, memos={}, approvals={}, summary=None)
            self._claim(doc)
        self.store.change(run_id(key), apply, create=True)

    def apply(self, key, operation):
        def mutate(doc):
            self._claim(doc)
            return operation(doc)
        return self.store.change(run_id(key), mutate)

    def checkpoint(self, key, obligor, step):
        return self.apply(key, lambda doc: self._watermark(doc, obligor, step))

    @staticmethod
    def _watermark(doc, obligor, step):
        entry = doc["watermark"].setdefault(obligor, {})
        entry.setdefault(step, doc["ownerRegion"])

    def _commit(self, doc, key, kind, payload, now):
        if key in doc["outbox"]:
            return doc["outbox"][key]["result"]
        doc["outbox"][key] = {
            "kind": kind, "status": "committed", "result": payload,
            "committedAt": now,
            "committedBy": {"region": self.region, "worker": self.worker, "fencingToken": self.epoch},
        }
        return payload

    def memo(self, key, obligor, memo, now):
        def apply(doc):
            result = self._commit(doc, f"{key}:{obligor}:memo", "memo", memo, now)
            doc["memos"][obligor] = result
            self._watermark(doc, obligor, "S6")
            return result
        return self.apply(key, apply)

    def request(self, key, obligor, deadline, now):
        def apply(doc):
            request = self._commit(doc, f"{key}:{obligor}:approval", "approval_request",
                                   {"status": "pending", "deadline": deadline}, now)
            return doc["approvals"].setdefault(obligor, dict(request))["deadline"]
        return self.apply(key, apply)

    def approve(self, key, obligor, decision, now):
        if decision not in ("approved", "rejected"):
            raise ValueError("Decision must be approved or rejected")

        def apply(doc):
            approval = doc["approvals"].get(obligor)
            if not approval:
                raise NotFound("Approval request")
            if approval.get("intent") == decision:
                return False
            if approval["status"] != "pending" or "intent" in approval or now >= approval["deadline"]:
                raise Conflict("Approval is closed, expired, or has a different decision")
            approval.update(intent=decision, receivedAt=now)
            return True

        # Ingress persists intent without changing worker ownership.
        return self.store.change(run_id(key), apply)

    def outcome(self, key, obligor, now):
        def apply(doc):
            approval = doc["approvals"][obligor]
            decision = approval.get("intent")
            if decision is None and now < approval["deadline"]:
                return None
            result = self._commit(doc, f"{key}:{obligor}:approval_outcome", "approval_outcome",
                                  decision or "timed_out", now)
            approval.update(status=result)
            self._watermark(doc, obligor, "S7")
            return result
        return self.apply(key, apply)

    def summary(self, key, payload, now):
        def apply(doc):
            doc["summary"] = self._commit(doc, f"{key}:summary", "summary", payload, now)
            self._watermark(doc, "batch", "S8")
            doc["status"] = "completed"
            return doc["summary"]
        return self.apply(key, apply)
