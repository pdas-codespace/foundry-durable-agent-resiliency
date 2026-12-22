"""Activity implementations shared by local and Azure execution."""

import time

from .domain import fixture, spread


def options(pacing=60, parallel=3, approval_timeout=1800):
    if (any(type(n) is not int for n in (pacing, parallel, approval_timeout))
            or not 0 <= pacing <= 600 or not 1 <= parallel <= 12
            or not 1 <= approval_timeout <= 86400):
        raise ValueError("Expected pacing 0-600s, concurrency 1-12 and approval timeout 1-86400s")
    return {"pacing": pacing, "parallel": parallel, "approval_timeout": approval_timeout}


class Activities:
    def __init__(self, state, *, loader=fixture, clock=time.time, sleep=time.sleep):
        self.state, self.loader, self.clock, self.sleep = state, loader, clock, sleep

    def execute(self, name, data):
        key, oid = data["key"], data.get("obligor")
        if name == "enter":
            return self.state.apply(key, lambda doc: None)
        if name == "load":
            self.state.apply(key, lambda doc: None)
            self.sleep(data["pacing"])
            result = self.loader(data["number"])
            if result.get("id") != oid:
                raise ValueError("Unexpected synthetic input ID")
            self.state.checkpoint(key, oid, "S1")
            return result
        if name == "spread":
            result = spread(data["financials"])
            self.state.checkpoint(key, oid, "S2")
            return result
        if name == "checkpoint":
            return self.state.checkpoint(key, oid, data["step"])
        now = int(self.clock())
        if name == "memo":
            self.state.memo(key, oid, data["payload"], now)
        elif name == "request":
            return self.state.request(key, oid, now + data["timeout"], now)
        elif name == "outcome":
            return self.state.outcome(key, oid, now)
        elif name == "summary":
            self.state.summary(key, data["payload"], now)
        else:
            raise ValueError(f"Unknown activity {name}")
