"""Run control from inside a graph.

Call these from a node (or a conditional gate function) to control the run
that is executing it. They record a request and return; the node finishes
normally, its update is applied, and the request takes effect before the
next node runs.

    from orkes.pilot import stop

    def plan(state):
        if state["cost"] > 5:
            stop("budget exceeded")   # the run ends after this node
        return {...}

After the run, `runner.status` is "STOPPED" and `runner.stop_reason` holds the
reason. `run()` returns the state normally; it doesn't raise.
"""
from typing import Any

from orkes.shared.context import run_var


def _current_runner(name: str):
    runner = run_var.get()
    if runner is None:
        raise RuntimeError(
            f"orkes.pilot.{name}() was called outside a running graph. Call it "
            "from a node or gate function while the graph runs. If the node "
            "started its own thread, the run context isn't copied to it."
        )
    return runner


def stop(reason: Any = None) -> None:
    """Ends the run before the next node, as "STOPPED" (not "FAILED").

    Args:
        reason: Why the run stopped, stored as `runner.stop_reason` and in the
            trace. Any JSON-serialisable value; usually a short string.

    Raises:
        RuntimeError: If called outside a running graph.
    """
    runner = _current_runner("stop")
    runner._request_stop(reason, runner._active_source)


__all__ = ["stop"]
