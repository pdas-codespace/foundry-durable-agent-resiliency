"""Bounded live workload driver; infrastructure changes remain in the Azure scripts."""

import argparse
import json
import sys
import time
from http.client import HTTPException
from pathlib import Path

from .evidence import api_base, compare, request, snapshot
from .state import run_id


def verify_complete(doc):
    """Require the actual business invariants, not just orchestration completion."""
    expected = {f"o{number:02}" for number in range(1, 13)}
    if doc["status"] != "completed" or doc["dtsStatus"].upper() != "COMPLETED":
        raise ValueError("Both business and DTS state must be completed")
    if set(doc["memos"]) != expected or any(not memo.get("citations") for memo in doc["memos"].values()):
        raise ValueError("Expected 12 cited memos")
    if set(doc["approvals"]) != {"o05", "o09"} or any(
        entry["status"] != "approved" for entry in doc["approvals"].values()
    ):
        raise ValueError("Expected exactly two approved outcomes, not timeouts")
    if doc["summary"] is None:
        raise ValueError("Summary missing")
    key = run_id(doc["runId"])
    expected_commits = {f"{key}:{oid}:memo": "memo" for oid in expected}
    for oid in ("o05", "o09"):
        expected_commits[f"{key}:{oid}:approval"] = "approval_request"
        expected_commits[f"{key}:{oid}:approval_outcome"] = "approval_outcome"
    expected_commits[f"{key}:summary"] = "summary"
    actual = doc["outbox"]
    if set(actual) != set(expected_commits) or any(
        actual[name]["kind"] != kind or actual[name]["status"] != "committed"
        for name, kind in expected_commits.items()
    ):
        raise ValueError("Expected exactly 17 committed outbox records with their original keys and kinds")
    if any(actual[f"{key}:{oid}:approval_outcome"]["result"] != "approved" for oid in ("o05", "o09")):
        raise ValueError("Outbox outcomes disagree with approved decisions")
    return {"runId": key, "memos": 12, "approvalRequests": 2, "outcomes": 2, "summaries": 1}


def preserved(before, after):
    result = compare(before, after)
    if any(result[name] for name in (
        "missingMemoIds", "changedMemoIds", "missingCommitKeys", "changedCommitKeys"
    )):
        raise ValueError("Committed business state was lost or changed: " + json.dumps(result))
    return result


def observe(base, key, *, until, region=None, epoch=None, timeout=1800, interval=10, approve=False,
            fetch=request, clock=time.monotonic, sleep=time.sleep):
    deadline = clock() + timeout
    sent = set()
    while True:
        # Fail explicitly on unavailable/malformed responses. Re-run with the SAME run ID.
        doc = fetch(base, key, "snapshot")
        if doc["runId"] != key:
            raise ValueError("API returned another run ID")
        if (doc.get("dtsStatus") or "").upper() in {"FAILED", "TERMINATED", "SUSPENDED"}:
            raise ValueError(f"Unhealthy DTS status: {doc['dtsStatus']}")
        for oid in ("o05", "o09"):
            entry = doc["approvals"].get(oid)
            if entry and entry["status"] in {"timed_out", "rejected"}:
                raise ValueError(f"{oid} closed without approval")
            if approve and entry and entry["status"] == "pending" and oid not in sent:
                fetch(base, key, "approve", oid, "approved")
                sent.add(oid)
        if until == "completed" and doc["status"] == "completed":
            verify_complete(doc)
            return doc
        if until in {"o05", "o09"} and doc["approvals"].get(until, {}).get("status") == "pending":
            return doc
        if until == "owner" and doc["ownerRegion"] == region and doc["fencingToken"] == epoch:
            return doc
        if clock() >= deadline:
            raise TimeoutError(f"Timed out waiting for {until}; run ID is {key}; do not start a new run")
        sleep(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    wait = commands.add_parser("wait")
    wait.add_argument("--live", action="store_true", required=True)
    wait.add_argument("--base", required=True, type=api_base)
    wait.add_argument("--run-id", required=True, type=run_id)
    wait.add_argument("--until", choices=("o05", "o09", "owner", "completed"), required=True)
    wait.add_argument("--region", choices=("a", "b"))
    wait.add_argument("--epoch", type=int)
    wait.add_argument("--timeout", type=int, default=1800)
    wait.add_argument("--approve-pending", action="store_true",
                      help="Authorize real approved decisions for both synthetic obligors")
    wait.add_argument("--output", type=Path, required=True)
    check = commands.add_parser("verify")
    check.add_argument("before", type=Path)
    check.add_argument("after", type=Path)
    try:
        args = parser.parse_args(argv)
        if args.action == "verify":
            result = preserved(json.loads(args.before.read_text(encoding="utf-8")),
                               json.loads(args.after.read_text(encoding="utf-8")))
        else:
            if args.output.exists():
                raise ValueError("Evidence output already exists")
            if args.timeout < 1:
                raise ValueError("Timeout must be positive")
            if args.until == "owner" and (args.region is None or args.epoch is None or args.epoch < 1):
                raise ValueError("--until owner requires --region and a positive --epoch")
            if args.approve_pending and args.until != "completed":
                raise ValueError("Automatic approval is allowed only with --until completed")
            doc = observe(args.base, args.run_id, until=args.until, region=args.region, epoch=args.epoch,
                          timeout=args.timeout, approve=args.approve_pending)
            redacted = snapshot(doc, args.until)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as output:
                json.dump(redacted, output, indent=2)
                output.write("\n")
            result = {"saved": str(args.output), "runId": args.run_id}
            if args.until == "completed":
                result.update(verify_complete(doc))
        print(json.dumps(result, indent=2))
    except (ValueError, KeyError, TypeError, AttributeError, OSError, HTTPException) as error:
        print(f"Azure drill failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
