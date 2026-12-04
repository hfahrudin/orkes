"""Ctrl+C and task cancellation end a run as STOPPED, not FAILED, and are re-raised."""
import asyncio
import os
import signal
import threading
import time
from typing import List, TypedDict

import pytest

from orkes.exporters import TraceSink
from orkes.graph.core import OrkesGraph
from orkes.pilot import stop


class State(TypedDict):
    log: List[str]


class RecordingSink(TraceSink):
    def __init__(self):
        self.ends = []

    def on_run_end(self, trace):
        self.ends.append((trace.status, trace.stop_source, trace.error))


def step(name):
    def node(state):
        state["log"] = state["log"] + [name]
        return state
    return node


def graph_with(middle, traced=True, sinks=None):
    """START -> a -> middle -> c -> END."""
    graph = OrkesGraph(State, traced=traced, trace_sinks=sinks)
    graph.add_node("a", step("a"))
    graph.add_node("b", middle)
    graph.add_node("c", step("c"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", "c")
    graph.add_edge("c", graph.END)
    return graph.compile()


def ctrl_c(state):
    raise KeyboardInterrupt


@pytest.mark.parametrize("traced", [True, False])
def test_ctrl_c_in_run_is_stopped_and_reraised(traced):
    sink = RecordingSink()
    runner = graph_with(ctrl_c, traced, sinks=[sink] if traced else None)
    with pytest.raises(KeyboardInterrupt):
        runner.run({"log": []})

    assert runner.status == "STOPPED"
    assert runner.stop_source == "interrupt"
    assert runner.stop_reason is None
    assert runner.graph_state["log"] == ["a"]  # b's work is lost
    if traced:
        assert runner.trace.status == "STOPPED"
        assert runner.trace.error is None
        assert runner.trace.failed_node is None
        assert runner.trace.final_state["log"] == ["a"]
        assert sink.ends == [("STOPPED", "interrupt", None)]


@pytest.mark.parametrize("traced", [True, False])
def test_ctrl_c_in_arun_is_stopped_and_reraised(traced):
    runner = graph_with(ctrl_c, traced)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(runner.arun({"log": []}))
    assert runner.status == "STOPPED"
    assert runner.stop_source == "interrupt"


@pytest.mark.parametrize("traced", [True, False])
def test_task_cancel_is_stopped_and_reraised(traced):
    sink = RecordingSink()

    async def slow(state):
        await asyncio.sleep(10)
        return state

    runner = graph_with(slow, traced, sinks=[sink] if traced else None)

    async def main():
        task = asyncio.create_task(runner.arun({"log": []}))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert runner.status == "STOPPED"
    assert runner.stop_source == "cancelled"
    assert runner.graph_state["log"] == ["a"]
    if traced:
        assert runner.trace.status == "STOPPED"
        assert runner.trace.error is None
        assert runner.trace.failed_node is None
        assert sink.ends == [("STOPPED", "cancelled", None)]


def test_cancel_during_aresume():
    from orkes.pilot import pause

    def a(state):
        pause("wait")
        return state

    async def slow(state):
        await asyncio.sleep(10)
        return state

    graph = OrkesGraph(State)
    graph.add_node("a", a)
    graph.add_node("b", slow)
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    runner = graph.compile()

    async def main():
        await runner.arun({"log": []})
        assert runner.status == "PAUSED"
        task = asyncio.create_task(runner.aresume())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert runner.status == "STOPPED"
    assert runner.stop_source == "cancelled"
    assert runner.trace.pause_reason == "wait"


def test_an_earlier_stop_request_is_kept():
    def b(state):
        stop("budget")
        raise KeyboardInterrupt

    runner = graph_with(b)
    with pytest.raises(KeyboardInterrupt):
        runner.run({"log": []})
    assert runner.status == "STOPPED"
    assert runner.stop_reason == "budget"
    assert runner.stop_source == "node:b"


def test_ctrl_c_inside_a_parallel_branch():
    graph = OrkesGraph(State)
    graph.add_node("fork", step("fork"))
    graph.add_node("x", ctrl_c)
    graph.add_node("y", step("y"))
    graph.add_node("agg", lambda state, branch_results: state)
    graph.add_edge(graph.START, "fork")
    graph.add_parallel_edges("fork", ["x", "y"], "agg")
    graph.add_edge("x", "agg")
    graph.add_edge("y", "agg")
    graph.add_edge("agg", graph.END)
    runner = graph.compile()
    with pytest.raises(KeyboardInterrupt):
        runner.run({"log": []})

    assert runner.status == "STOPPED"
    assert runner.trace.failed_node is None
    assert runner.graph_state["log"] == ["fork"]


def test_the_runner_is_usable_after_an_interrupt():
    calls = {"n": 0}

    def flaky(state):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyboardInterrupt
        state["log"] = state["log"] + ["b"]
        return state

    runner = graph_with(flaky)
    with pytest.raises(KeyboardInterrupt):
        runner.run({"log": []})
    result = runner.run({"log": []})
    assert result["log"] == ["a", "b", "c"]
    assert runner.status == "FINISHED"
    assert runner.stop_source is None


@pytest.mark.skipif(not hasattr(signal, "SIGINT") or os.name == "nt", reason="needs POSIX signals")
def test_a_real_sigint_during_a_node():
    """The same path a real Ctrl+C takes: SIGINT to the process while a node runs."""
    def slow(state):
        time.sleep(5)
        return state

    runner = graph_with(slow)
    timer = threading.Timer(0.1, os.kill, args=(os.getpid(), signal.SIGINT))
    timer.start()
    started = time.time()
    with pytest.raises(KeyboardInterrupt):
        runner.run({"log": []})
    timer.cancel()

    assert time.time() - started < 2           # cut into the node, didn't wait for it
    assert runner.status == "STOPPED"
    assert runner.trace.status == "STOPPED"
    assert runner.stop_source == "interrupt"
