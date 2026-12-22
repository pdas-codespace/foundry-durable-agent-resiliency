"""Replay the shared credit workflow one checkpointable operation at a time."""

from copy import deepcopy

from .state import run_id
from .workflow import Parallel, batch, review


def initial(key, options):
    return {"runId": run_id(key), "options": deepcopy(options), "batch": [],
            "obligor": [], "group": []}


def next_operation(generator, journal):
    result = None
    try:
        operation = generator.send(None)
        for result in journal:
            operation = generator.send(result)
    except StopIteration as finished:
        return None, finished.value
    return operation, None


async def advance(progress, execute):
    """Run at most one external operation; return the next serializable checkpoint."""
    state = deepcopy(progress)
    key, options = state["runId"], state["options"]
    while True:
        op, result = next_operation(batch(key, options), state["batch"])
        if op is None:
            return state, {"kind": "completed", "result": result}
        if isinstance(op, Parallel):
            position = len(state["group"])
            if position == len(op.obligors):
                state["batch"].append(state["group"])
                state["group"] = []
                continue
            number = op.obligors[position]
            child, result = next_operation(review(key, number, options), state["obligor"])
            if child is None:
                state["group"].append(result)
                state["obligor"] = []
                continue
            state["obligor"].append(await execute(child))
            return state, {"kind": "step", "obligor": f"o{number:02}",
                           "step": getattr(child, "step", getattr(child, "name", type(child).__name__))}
        state["batch"].append(await execute(op))
        return state, {"kind": "step", "obligor": "batch",
                       "step": getattr(op, "step", getattr(op, "name", type(op).__name__))}
