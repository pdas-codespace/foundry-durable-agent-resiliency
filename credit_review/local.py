"""Credential-free journal driver; explicitly not DTS or Cosmos emulation."""

import json

from .activities import Activities
from .domain import mock_agent
from .state import RunState, SqliteStore
from .workflow import Activity, AgentCall, Parallel, Retry, Wait, batch, review


class Paused(RuntimeError):
    pass


class Local:
    def __init__(self, directory, region="a", epoch=1):
        self.business = SqliteStore(directory / "business.sqlite")
        self.history = SqliteStore(directory / "history.sqlite")
        self.state = RunState(self.business, region, epoch, f"local-{region}")

    def start(self, key, options):
        self.state.start(key, options)
        self.history.change(key, lambda doc: (doc.setdefault("entries", {}),
                            doc.setdefault("executions", []), doc.setdefault("time", 0)), create=True)

    def advance(self, key, seconds):
        if seconds < 0:
            raise ValueError("Clock cannot move backwards")
        return self.history.change(key, lambda doc: doc.update(time=doc["time"] + seconds))

    def approve(self, key, obligor, decision):
        return self.state.approve(key, obligor, decision, self.history.read(key)["time"])

    def lose_latest(self, key, count):
        """Drop a simulated unreplicated suffix, leaving business state intact."""
        def mutate(doc):
            if not 0 <= count <= len(doc["entries"]):
                raise ValueError("Loss must be between zero and the number of completed actions")
            for _ in range(count):
                doc["entries"].popitem()
        self.history.change(key, mutate)

    def run(self, key, *, fault=None):
        options = self.business.read(key)["options"]
        activities = Activities(self.state, clock=lambda: self.history.read(key)["time"],
                                sleep=lambda _: None)
        self.state.apply(key, lambda doc: None)

        def execute(generator, actor):
            result = None
            index = 0
            while True:
                try:
                    op = generator.send(result)
                except StopIteration as stop:
                    return stop.value
                if isinstance(op, Parallel):
                    results, pauses = [], []
                    for number in op.obligors:
                        try:
                            results.append(execute(review(key, number, options), f"o{number:02}"))
                        except Paused as error:
                            pauses.append(str(error))
                    if pauses:
                        raise Paused("; ".join(pauses))
                    result = results
                    continue
                entry = f"{actor}:{index:03}"
                index += 1
                history = self.history.read(key)
                if entry in history["entries"]:
                    result = history["entries"][entry]["result"]
                    continue
                if isinstance(op, Wait):
                    approval = self.business.read(key)["approvals"][op.obligor]
                    if "intent" not in approval and history["time"] < op.deadline:
                        raise Paused(f"{actor} waits for approval until t={op.deadline}")
                    result = None
                elif isinstance(op, Retry):
                    result = None
                elif isinstance(op, Activity):
                    if fault:
                        fault(actor, op, "before")
                    result = activities.execute(op.name, op.args)
                elif isinstance(op, AgentCall):
                    if fault:
                        fault(actor, op, "before")
                    result = json.dumps(mock_agent(op.name, op.inputs))
                else:
                    raise TypeError(f"Unexpected operation: {op!r}")
                label = op.name if isinstance(op, Activity) else getattr(op, "step", type(op).__name__)
                event = {"entry": entry, "actor": actor, "action": label, "region": self.state.region}
                self.history.change(key, lambda doc: doc["executions"].append(event))
                if fault:
                    fault(actor, op, "after")
                self.history.change(key, lambda doc: doc["entries"].update({entry: {**event, "result": result}}))

        return execute(batch(key, options), "batch")
