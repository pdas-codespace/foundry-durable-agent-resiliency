"""Replay-safe workflow. Only the driver performs I/O or reads wall-clock time."""

import json
from dataclasses import dataclass

from .domain import needs_approval, policy_flags, rating_inputs, validate


@dataclass(frozen=True)
class Activity:
    name: str
    args: dict


@dataclass(frozen=True)
class AgentCall:
    name: str
    inputs: dict
    step: str


@dataclass(frozen=True)
class Wait:
    deadline: int
    key: str
    obligor: str


@dataclass(frozen=True)
class Retry:
    seconds: int


@dataclass(frozen=True)
class Parallel:
    obligors: tuple


def ask(name, inputs, step):
    failure = "durable call failed"
    for attempt in range(12):
        result = yield AgentCall(name, inputs, step)
        if result is not None:
            try:
                return validate(name, inputs, json.loads(result))
            except json.JSONDecodeError:
                failure = "output was not valid JSON"
            except ValueError as error:
                failure = str(error)
        else:
            failure = "durable call failed"
        if attempt != 11:
            yield Retry(60)
    raise RuntimeError(f"{step} {name} failed after 12 attempts: {failure}")


def review(key, number, options):
    oid = f"o{number:02}"

    def activity(name, **kwargs):
        return Activity(name, {"key": key, "obligor": oid, **kwargs})

    financials = yield activity("load", number=number, pacing=options["pacing"])
    ratios = yield activity("spread", financials=financials)
    policy = yield from ask("PolicyAgent", {"sector": financials["sector"],
                            **policy_flags(financials, ratios)}, "S3")
    yield activity("checkpoint", step="S3")
    market = yield from ask("MarketIntelAgent", {"sector": financials["sector"]}, "S4")
    yield activity("checkpoint", step="S4")
    rating = yield from ask("RiskRaterAgent", rating_inputs(financials, ratios, policy, market), "S5")
    yield activity("checkpoint", step="S5")
    memo = yield from ask("MemoWriterAgent", {"borrower": oid, "ratios": ratios,
                          "policy": policy, "market": market, "rating": rating}, "S6")
    yield activity("memo", payload={"text": memo["text"], "rating": rating,
                                   "citations": policy["citations"] + [s["url"] for s in market["signals"]]})
    decision = "not_required"
    if needs_approval(rating, policy):
        deadline = yield activity("request", timeout=options["approval_timeout"])
        decision = yield activity("outcome")
        while decision is None:
            yield Wait(deadline, key, oid)
            decision = yield activity("outcome")
    return {"obligor": oid, "rating": rating["proposed"], "approval": decision}


def batch(key, options):
    yield Activity("enter", {"key": key})
    results = []
    numbers = tuple(range(1, 13))
    parallel = options["parallel"]
    for offset in range(0, len(numbers), parallel):
        results.extend((yield Parallel(numbers[offset:offset + parallel])))
    summary = yield from ask("MemoWriterAgent", {"results": results}, "S8")
    yield Activity("summary", {"key": key, "payload": {"text": summary["text"], "results": results}})
    return {"runId": key, "reviewed": len(results)}
