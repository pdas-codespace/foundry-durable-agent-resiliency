"""Opt-in API operations and redacted snapshots for manually controlled drills."""

import argparse
import copy
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .state import run_id


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_base(value):
    parsed = urlsplit(value)
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.path not in ("", "/")):
        raise ValueError("API base must be an origin without credentials, path, query or fragment")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")
    ):
        raise ValueError("Use HTTPS except for a loopback API")
    return value.rstrip("/")


def request(base, key, action, obligor=None, decision=None):
    token_name = "APPROVAL_TOKEN" if action == "approve" else "API_TOKEN"
    token = os.getenv(token_name, "")
    if not token:
        raise ValueError(f"Set {token_name} in the request shell")
    path = f"/runs/{run_id(key)}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    body = None
    method = "GET" if action == "snapshot" else "POST"
    if action == "approve":
        path += f"/approvals/{obligor}"
        body = json.dumps({"decision": decision}).encode()
        headers["Content-Type"] = "application/json"
    req = Request(api_base(base) + path, data=body, headers=headers, method=method)
    with build_opener(NoRedirect()).open(req, timeout=30) as response:
        data = response.read(2_000_001)
        if len(data) > 2_000_000:
            raise ValueError("API response exceeds evidence size limit")
        return json.loads(data)


def digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def snapshot(doc, label):
    if not isinstance(doc, dict):
        raise ValueError("Expected a run state object")
    key = run_id(doc["runId"])
    memos, outbox = doc["memos"], doc["outbox"]
    approvals, watermark = doc["approvals"], doc["watermark"]
    if not all(isinstance(item, dict) for item in (memos, outbox, approvals, watermark)):
        raise ValueError("Invalid run state shape")
    return {
        "schema": 1,
        "label": label,
        "observedAt": datetime.now(timezone.utc).isoformat(),
        "runId": key,
        "status": doc["status"],
        "dtsStatus": doc["dtsStatus"],
        "ownerRegion": doc["ownerRegion"],
        "fencingToken": doc["fencingToken"],
        "ownership": copy.deepcopy(doc["ownership"]),
        "watermark": copy.deepcopy(watermark),
        "memoHashes": {oid: digest(memo) for oid, memo in memos.items()},
        "approvals": {oid: {"status": entry["status"]} for oid, entry in approvals.items()},
        "outbox": {k: {"kind": entry["kind"], "status": entry["status"],
                       "committedAt": entry["committedAt"], "committedBy": copy.deepcopy(entry["committedBy"]),
                       "resultHash": digest(entry["result"])} for k, entry in outbox.items()},
        "hasSummary": doc["summary"] is not None,
    }


def compare(before, after):
    if before["schema"] != 1 or after["schema"] != 1 or before["runId"] != after["runId"]:
        raise ValueError("Snapshots must be schema 1 and belong to the same run")
    missing_memos = sorted(set(before["memoHashes"]) - set(after["memoHashes"]))
    changed_memos = sorted(k for k in before["memoHashes"].keys() & after["memoHashes"].keys()
                           if before["memoHashes"][k] != after["memoHashes"][k])
    missing_commits = sorted(set(before["outbox"]) - set(after["outbox"]))
    changed_commits = sorted(k for k in before["outbox"].keys() & after["outbox"].keys()
                             if before["outbox"][k] != after["outbox"][k])
    return {"runId": before["runId"], "missingMemoIds": missing_memos,
            "changedMemoIds": changed_memos, "missingCommitKeys": missing_commits,
            "changedCommitKeys": changed_commits,
            "note": "Snapshot comparison cannot prove replay counts, stale-write rejection, "
                    "RTO, or absence of external duplicate effects; inspect telemetry and history."}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("start", "approve", "snapshot"):
        command = commands.add_parser(action)
        command.add_argument("--live", action="store_true", required=True,
                             help="Explicitly opt in to an HTTP call against the supplied API")
        command.add_argument("--base", required=True)
        command.add_argument("--run-id", required=True, type=run_id)
        if action == "approve":
            command.add_argument("--obligor", required=True, choices=("o05", "o09"))
            command.add_argument("--decision", required=True, choices=("approved", "rejected"))
        if action == "snapshot":
            command.add_argument("--label", required=True)
            command.add_argument("--output", required=True, type=Path)
    comp = commands.add_parser("compare")
    comp.add_argument("before", type=Path)
    comp.add_argument("after", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "compare":
            result = compare(json.loads(args.before.read_text(encoding="utf-8")),
                             json.loads(args.after.read_text(encoding="utf-8")))
        else:
            if args.action == "snapshot" and args.output.exists():
                raise ValueError("Evidence output already exists; choose a fresh path")
            result = request(args.base, args.run_id, args.action,
                             getattr(args, "obligor", None), getattr(args, "decision", None))
            if args.action == "snapshot":
                result = snapshot(result, args.label)
                if result["runId"] != args.run_id:
                    raise ValueError("API returned a different run ID")
                args.output.parent.mkdir(parents=True, exist_ok=True)
                with args.output.open("x", encoding="utf-8") as output:
                    json.dump(result, output, indent=2)
                    output.write("\n")
                result = {"saved": str(args.output), "runId": result["runId"]}
        print(json.dumps(result, indent=2))
    except (ValueError, KeyError, TypeError, OSError, URLError, HTTPError) as error:
        print(f"Evidence command failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
