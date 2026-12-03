"""Run control from inside a graph.

Call these from a node (or a conditional gate function) to control the run
that is executing it. They are shortcuts for `runner.pause()` / `runner.stop()`
on that run's runner; from outside a run, call the runner methods.

They record a request and return; the node finishes normally, its update is
applied, and the request takes effect before the next node runs.

    from orkes.pilot import pause, stop

    def plan(state):
        if state["cost"] > 5:
            stop("budget exceeded")   # the run ends after this node
        if state["risky"]:
            pause("review the plan")  # the run halts after this node
        return {...}

`run()` returns the state normally; it doesn't raise. Check `runner.status`:
"STOPPED" (with `runner.stop_reason`) or "PAUSED" (with `runner.pause_reason`;
call `runner.resume()` to continue).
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


def pause(reason: Any = None) -> None:
    """Pauses the run before the next node, as "PAUSED".

    `run()` returns the state so far; `runner.resume()` continues from the
    next node. Called inside a parallel branch (or in the node that starts
    one), the pause waits for every branch and lands before the aggregation
    node. Called in the last node before END, it does nothing: there's
    nothing left to resume.

    Args:
        reason: Why the run paused, stored as `runner.pause_reason` and in the
            trace. Any JSON-serialisable value; usually a short string.

    Raises:
        RuntimeError: If called outside a running graph.
    """
    _current_runner("pause").pause(reason)


def stop(reason: Any = None) -> None:
    """Ends the run before the next node, as "STOPPED" (not "FAILED").

    Args:
        reason: Why the run stopped, stored as `runner.stop_reason` and in the
            trace. Any JSON-serialisable value; usually a short string.

    Raises:
        RuntimeError: If called outside a running graph.
    """
    _current_runner("stop").stop(reason)


__all__ = ["pause", "stop"]
