"""orkes.pilot.stop(): a node or gate ends the run cleanly as STOPPED."""
import asyncio
from typing import Dict, List, TypedDict

import pytest

from orkes.exporters import TraceSink
from orkes.graph.core import OrkesGraph
from orkes.pilot import stop


class State(TypedDict):
    log: List[str]
    cost: int


# Every test runs in all four modes: run()/arun(), traced/untraced.
MODES = [("sync", True), ("sync", False), ("async", True), ("async", False)]


def execute(app, state, mode):
    if mode == "sync":
        return app.run(state)
    return asyncio.run(app.arun(state))


def step(name, stop_reason=None):
    def node(state):
        state["log"] = state["log"] + [name]
        if stop_reason is not None:
            stop(stop_reason)
        return state
    return node


def linear(traced, stop_at=None, sinks=None):
    """START -> a -> b -> c -> END, stopping in `stop_at` if given."""
    graph = OrkesGraph(State, traced=traced, trace_sinks=sinks)
    for name in ["a", "b", "c"]:
        graph.add_node(name, step(name, "budget" if name == stop_at else None))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", "c")
    graph.add_edge("c", graph.END)
    return graph.compile()


@pytest.mark.parametrize("mode,traced", MODES)
def test_stop_in_a_node_ends_before_the_next_node(mode, traced):
    app = linear(traced, stop_at="b")
    result = execute(app, {"log": [], "cost": 0}, mode)

    assert result["log"] == ["a", "b"]          # b's update applied, c never ran
    assert app.status == "STOPPED"
    assert app.stop_reason == "budget"
    assert app.stop_source == "node:b"
    if traced:
        assert app.trace.status == "STOPPED"
        assert app.trace.stop_reason == "budget"
        assert app.trace.stop_source == "node:b"
        assert app.trace.error is None
        assert app.trace.failed_node is None
        assert app.trace.final_state["log"] == ["a", "b"]
        assert all(e.error is None for e in app.trace.edges_trace)


@pytest.mark.parametrize("mode,traced", MODES)
def test_stop_in_the_last_node_before_end(mode, traced):
    app = linear(traced, stop_at="c")
    result = execute(app, {"log": [], "cost": 0}, mode)

    assert result["log"] == ["a", "b", "c"]
    assert app.status == "STOPPED"
    if traced:
        assert app.trace.status == "STOPPED"


@pytest.mark.parametrize("mode,traced", MODES)
def test_run_without_stop_finishes(mode, traced):
    app = linear(traced)
    assert app.status == "IDLE"
    result = execute(app, {"log": [], "cost": 0}, mode)

    assert result["log"] == ["a", "b", "c"]
    assert app.status == "FINISHED"
    assert app.stop_reason is None


@pytest.mark.parametrize("mode,traced", MODES)
def test_next_run_after_a_stop_starts_clean(mode, traced):
    graph = OrkesGraph(State, traced=traced)

    def maybe_stop(state):
        state["log"] = state["log"] + ["a"]
        if state["cost"] > 5:
            stop("budget")
        return state

    graph.add_node("a", maybe_stop)
    graph.add_node("b", step("b"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    app = graph.compile()

    execute(app, {"log": [], "cost": 10}, mode)
    assert app.status == "STOPPED"

    result = execute(app, {"log": [], "cost": 0}, mode)
    assert result["log"] == ["a", "b"]
    assert app.status == "FINISHED"
    assert app.stop_reason is None and app.stop_source is None
    if traced:
        assert app.trace.status == "FINISHED"
        assert app.trace.stop_reason is None


@pytest.mark.parametrize("mode,traced", MODES)
def test_stop_in_a_gate_function(mode, traced):
    graph = OrkesGraph(State, traced=traced)
    graph.add_node("a", step("a"))
    graph.add_node("b", step("b"))

    def gate(state):
        stop("gate says no")
        return "go"

    graph.add_edge(graph.START, "a")
    graph.add_conditional_edge("a", gate, {"go": "b", "end": "END"})
    graph.add_edge("b", graph.END)
    app = graph.compile()
    result = execute(app, {"log": [], "cost": 0}, mode)

    assert result["log"] == ["a"]
    assert app.status == "STOPPED"
    assert app.stop_source == "gate:a"


@pytest.mark.parametrize("mode,traced", MODES)
def test_first_stop_reason_wins(mode, traced):
    graph = OrkesGraph(State, traced=traced)

    def twice(state):
        stop("first")
        stop("second")
        return state

    graph.add_node("a", twice)
    graph.add_node("b", step("b"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    app = graph.compile()
    execute(app, {"log": [], "cost": 0}, mode)
    assert app.stop_reason == "first"


def test_stop_outside_a_run_raises():
    with pytest.raises(RuntimeError, match="outside a running graph"):
        stop("nope")


def test_reason_can_be_structured():
    graph = OrkesGraph(State)
    graph.add_node("a", lambda s: (stop({"code": 42, "why": "budget"}), s)[1])
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", graph.END)
    app = graph.compile()
    app.run({"log": [], "cost": 0})
    assert app.trace.stop_reason == {"code": 42, "why": "budget"}


# --- parallel branches -------------------------------------------------------

def parallel(traced, stop_at):
    """START -> fork -> [a1 -> a2, b1] -> agg -> after -> END."""
    graph = OrkesGraph(State, traced=traced)
    graph.add_node("fork", step("fork"))
    for name in ["a1", "a2", "b1"]:
        graph.add_node(name, step(name, "stop in branch" if name == stop_at else None))

    def agg(state, branch_results: Dict[str, State]):
        state["log"] = state["log"] + ["agg"]
        return state

    graph.add_node("agg", agg)
    graph.add_node("after", step("after"))
    graph.add_edge(graph.START, "fork")
    graph.add_parallel_edges("fork", ["a1", "b1"], "agg")
    graph.add_edge("a1", "a2")
    graph.add_edge("a2", "agg")
    graph.add_edge("b1", "agg")
    graph.add_edge("agg", "after")
    graph.add_edge("after", graph.END)
    return graph.compile()


@pytest.mark.parametrize("stop_at", ["a1", "a2"], ids=["middle-of-branch", "last-of-branch"])
@pytest.mark.parametrize("mode,traced", MODES)
def test_stop_inside_a_branch_skips_siblings_and_aggregation(mode, traced, stop_at):
    app = parallel(traced, stop_at)
    result = execute(app, {"log": [], "cost": 0}, mode)

    # Branch results are dropped: the state is the pre-fork state plus the
    # fork node's own update. b1, agg and after never ran.
    assert result["log"] == ["fork"]
    assert app.status == "STOPPED"
    assert app.stop_source == f"node:{stop_at}"
    if traced:
        assert app.trace.status == "STOPPED"
        assert app.trace.error is None
        assert app.trace.failed_node is None
        ran = [e.from_node for e in app.trace.edges_trace]
        assert "b1" not in ran and "agg" not in ran
        assert all(e.error is None for e in app.trace.edges_trace)


# --- sinks -------------------------------------------------------------------

class RecordingSink(TraceSink):
    def __init__(self):
        self.ends = []

    def on_run_end(self, trace):
        self.ends.append((trace.status, trace.stop_reason))


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_sinks_see_stopped_once(mode):
    sink = RecordingSink()
    app = linear(True, stop_at="a", sinks=[sink])
    execute(app, {"log": [], "cost": 0}, mode)
    assert sink.ends == [("STOPPED", "budget")]
