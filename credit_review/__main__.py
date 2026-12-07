"""Run the synthetic workspace locally or connect to existing Azure resources."""

import argparse
import json
from pathlib import Path

from .activities import options
from .domain import fixture
from .local import Local, Paused
from .state import Conflict, NotFound, run_id


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m credit_review")
    modes = parser.add_subparsers(dest="mode", required=True)
    local = modes.add_parser("local", help="Run the credential-free simulator (one worker at a time)")
    local.add_argument("--directory", type=Path, default=Path(".runtime"))
    local.add_argument("--region", choices=["a", "b"], default="a")
    local.add_argument("--epoch", type=int, default=1)
    commands = local.add_subparsers(dest="command", required=True)
    for name in ("start", "run", "status", "history", "approve", "advance", "lose-latest"):
        command = commands.add_parser(name)
        command.add_argument("run_id", type=run_id)
        if name == "approve":
            command.add_argument("obligor", choices=["o05", "o09"])
            command.add_argument("decision", choices=["approved", "rejected"])
        if name in ("advance", "lose-latest"):
            command.add_argument("amount", type=int)
    live = modes.add_parser("azure", help="Connect to existing Azure resources; never provisions them")
    live.add_argument("--region", required=True, choices=["a", "b"])
    live_commands = live.add_subparsers(dest="command", required=True)
    live_commands.add_parser("worker")
    api = live_commands.add_parser("api")
    api.add_argument("--host", default="127.0.0.1")
    api.add_argument("--port", type=int, default=8080)
    hosted_api = live_commands.add_parser("hosted-approvals")
    hosted_api.add_argument("--host", default="127.0.0.1")
    hosted_api.add_argument("--port", type=int, default=8080)
    seed = modes.add_parser("fixtures", help="Write the synthetic obligor JSON files for blob upload")
    seed.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.mode == "azure":
            from .azure_runtime import serve, worker
            if args.command == "worker":
                worker(args.region)
            else:
                serve(args.region, args.host, args.port, hosted=args.command == "hosted-approvals")
            return 0
        if args.mode == "fixtures":
            args.directory.mkdir(parents=True, exist_ok=True)
            for number in range(1, 13):
                data = fixture(number)
                (args.directory / f"{data['id']}.json").write_text(
                    json.dumps(data, indent=2) + "\n", encoding="utf-8")
            return 0
        driver = Local(args.directory, args.region, args.epoch)
        key = args.run_id
        if args.command == "start":
            driver.start(key, options(pacing=0))
            result = {"runId": key, "status": "started"}
        elif args.command == "run":
            result = driver.run(key)
        elif args.command == "approve":
            result = {"accepted": driver.approve(key, args.obligor, args.decision)}
        elif args.command == "advance":
            driver.advance(key, args.amount)
            result = {"time": driver.history.read(key)["time"]}
        elif args.command == "lose-latest":
            driver.lose_latest(key, args.amount)
            result = {"dropped": args.amount}
        elif args.command == "status":
            result = driver.business.read(key)
        else:
            result = driver.history.read(key)
        print(json.dumps(result, indent=2))
    except Paused as error:
        print(json.dumps({"status": "paused", "reason": str(error)}))
    except (NotFound, Conflict, ValueError) as error:
        parser.exit(1, f"Error: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
