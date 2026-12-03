"""orkes.pilot.pause() and runner.resume(): a node halts the run, the caller continues it."""
import asyncio
import time
from typing import Dict, List, TypedDict

import pytest

from orkes.exporters import TraceSink
from orkes.graph.core import OrkesGraph
from orkes.pilot import pause, stop


class State(TypedDict):
    log: List[str]
    n: int


# Every test runs in all four modes: run()/arun(), traced/untraced.
MODES = [("sync", True), ("sync", False), ("async", True), ("async", False)]


def execute(app, state, mode):
    if mode == "sync":
        return app.run(state)
    return asyncio.run(app.arun(state))


def resume(app, mode):
    if mode == "sync":
        return app.resume()
    return asyncio.run(app.aresume())


def step(name, pause_reason=None):
    def node(state):
        state["log"] = state["log"] + [name]
        if pause_reason is not None:
            pause(pause_reason)
        return state
    return node


def linear(traced, pause_at=None, sinks=None):
    """START -> a -> b -> c -> END, pausing in `pause_at` if given."""
    graph = OrkesGraph(State, traced=traced, trace_sinks=sinks)
    for name in ["a", "b", "c"]:
        graph.add_node(name, step(name, "review" if name == pause_at else None))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", "c")
    graph.add_edge("c", graph.END)
    return graph.compile()


@pytest.mark.parametrize("mode,traced", MODES)
def test_pause_then_resume_matches_an_uninterrupted_run(mode, traced):
    app = linear(traced, pause_at="a")
    result = execute(app, {"log": [], "n": 0}, mode)

    assert result["log"] == ["a"]
    assert app.status == "PAUSED"
    assert app.pause_reason == "review"
    assert app.pause_source == "node:a"
    run_id = app.run_id
    if traced:
        assert app.trace.status == "PAUSED"
        assert app.trace.final_state["log"] == ["a"]
        assert app.trace.pause_reason == "review"

    result = resume(app, mode)
    assert result["log"] == ["a", "b", "c"]
    assert app.status == "FINISHED"
    assert app.run_id == run_id
    if traced:
        assert app.trace.status == "FINISHED"
        assert [e.from_node for e in app.trace.edges_trace] == ["START", "a", "b", "c"]
        assert app.trace.final_state["log"] == ["a", "b", "c"]
        assert app.trace.error is None


@pytest.mark.parametrize("mode,traced", MODES)
def test_edits_while_paused_are_seen_on_resume(mode, traced):
    app = linear(traced, pause_at="a")
    execute(app, {"log": [], "n": 0}, mode)
    app.graph_state["n"] = 42
    app.graph_state["log"] = ["edited"]

    result = resume(app, mode)
    assert result["n"] == 42
    assert result["log"] == ["edited", "b", "c"]


@pytest.mark.parametrize("mode,traced", MODES)
def test_pause_in_the_last_node_finishes(mode, traced):
    app = linear(traced, pause_at="c")
    result = execute(app, {"log": [], "n": 0}, mode)

    assert result["log"] == ["a", "b", "c"]
    assert app.status == "FINISHED"
    assert app.pause_reason is None
    if traced:
        assert app.trace.status == "FINISHED"
        assert app.trace.pauses[0]["ignored"] is True


@pytest.mark.parametrize("mode,traced", MODES)
def test_resume_when_not_paused_raises(mode, traced):
    app = linear(traced)
    with pytest.raises(RuntimeError, match="needs a paused run"):
        resume(app, mode)                      # IDLE
    execute(app, {"log": [], "n": 0}, mode)
    with pytest.raises(RuntimeError, match="needs a paused run"):
        resume(app, mode)                      # FINISHED


def test_pause_outside_a_run_raises():
    with pytest.raises(RuntimeError, match="outside a running graph"):
        pause("nope")


@pytest.mark.parametrize("mode,traced", MODES)
def test_pause_in_a_gate_then_resume_follows_the_chosen_branch(mode, traced):
    graph = OrkesGraph(State, traced=traced)
    graph.add_node("a", step("a"))
    graph.add_node("yes", step("yes"))
    graph.add_node("no", step("no"))

    def gate(state):
        pause("check the route")
        return "yes"

    graph.add_edge(graph.START, "a")
    graph.add_conditional_edge("a", gate, {"yes": "yes", "no": "no"})
    graph.add_edge("yes", graph.END)
    graph.add_edge("no", graph.END)
    app = graph.compile()

    execute(app, {"log": [], "n": 0}, mode)
    assert app.status == "PAUSED"
    assert app.pause_source == "gate:a"

    result = resume(app, mode)
    assert result["log"] == ["a", "yes"]
    assert app.status == "FINISHED"


@pytest.mark.parametrize("mode,traced", MODES)
def test_first_pause_reason_wins(mode, traced):
    graph = OrkesGraph(State, traced=traced)

    def twice(state):
        pause("first")
        pause("second")
        return state

    graph.add_node("a", twice)
    graph.add_node("b", step("b"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    app = graph.compile()
    execute(app, {"log": [], "n": 0}, mode)

    assert app.pause_reason == "first"
    if traced:
        assert [(p["reason"], p["ignored"]) for p in app.trace.pauses] == [
            ("first", False), ("second", True)
        ]


@pytest.mark.parametrize("mode,traced", MODES)
def test_stop_wins_over_pause(mode, traced):
    graph = OrkesGraph(State, traced=traced)

    def both(state):
        pause("look")
        stop("abort")
        return state

    graph.add_node("a", both)
    graph.add_node("b", step("b"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    app = graph.compile()
    execute(app, {"log": [], "n": 0}, mode)

    assert app.status == "STOPPED"
    assert app.pause_reason is None
    if traced:
        assert app.trace.pauses[0]["ignored"] is True


@pytest.mark.parametrize("mode,traced", MODES)
def test_pause_after_a_stop_is_ignored(mode, traced):
    graph = OrkesGraph(State, traced=traced)

    def both(state):
        stop("abort")
        pause("look")
        return state

    graph.add_node("a", both)
    graph.add_node("b", step("b"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    app = graph.compile()
    execute(app, {"log": [], "n": 0}, mode)
    assert app.status == "STOPPED"


@pytest.mark.parametrize("mode,traced", MODES)
def test_stop_after_resume(mode, traced):
    graph = OrkesGraph(State, traced=traced)
    graph.add_node("a", step("a", "review"))
    graph.add_node("b", lambda s: (stop("rejected"), s)[1])
    graph.add_node("c", step("c"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", "c")
    graph.add_edge("c", graph.END)
    app = graph.compile()

    execute(app, {"log": [], "n": 0}, mode)
    result = resume(app, mode)
    assert result["log"] == ["a"]
    assert app.status == "STOPPED"
    assert app.stop_source == "node:b"
    assert app.pause_reason == "review"        # the last pause is kept


# --- loops -------------------------------------------------------------------

def loop_graph(traced, max_passes):
    """START -> work (loops on itself, pausing every pass) -> END when n == 10."""
    graph = OrkesGraph(State, traced=traced)

    def work(state):
        state["n"] += 1
        pause(f"pass {state['n']}")
        return state

    graph.add_node("work", work)
    graph.add_edge(graph.START, "work")
    graph.add_conditional_edge(
        "work", lambda s: "done" if s["n"] >= 10 else "again",
        {"again": "work", "done": "END"}, max_passes=max_passes,
    )
    return graph.compile()


@pytest.mark.parametrize("mode,traced", MODES)
def test_pause_in_a_loop_resumes_many_times(mode, traced):
    app = loop_graph(traced, max_passes=25)
    execute(app, {"log": [], "n": 0}, mode)
    pauses = 0
    while app.status == "PAUSED":
        pauses += 1
        resume(app, mode)

    assert app.status == "FINISHED"
    assert app.graph_state["n"] == 10
    assert pauses == 9                         # the 10th pass ends at END
    if traced:
        taken = [p for p in app.trace.pauses if not p["ignored"]]
        assert len(taken) == 9
        assert all(p["resumed_at"] >= p["at"] for p in taken)


@pytest.mark.parametrize("mode,traced", MODES)
def test_max_passes_holds_across_resumes(mode, traced):
    app = loop_graph(traced, max_passes=3)
    execute(app, {"log": [], "n": 0}, mode)
    with pytest.raises(RuntimeError, match="max_passes"):
        while app.status == "PAUSED":
            resume(app, mode)
    assert app.status == "FAILED"
    # The limit is checked before a pass runs its node: 3 passes ran, the 4th
    # was refused. Same as the graph without pauses.
    assert app.graph_state["n"] == 3


# --- parallel branches -------------------------------------------------------

def parallel(traced, pause_at):
    """START -> fork -> [a1 -> a2, b1] -> agg -> after -> END."""
    graph = OrkesGraph(State, traced=traced)
    graph.add_node("fork", step("fork", "at fork" if pause_at == "fork" else None))
    for name in ["a1", "a2", "b1"]:
        graph.add_node(name, step(name, "in branch" if name == pause_at else None))

    def agg(state, branch_results: Dict[str, State]):
        merged = [n for r in branch_results.values() for n in r["log"] if n not in state["log"]]
        state["log"] = state["log"] + sorted(merged) + ["agg"]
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


@pytest.mark.parametrize("pause_at", ["fork", "a1", "a2", "b1"])
@pytest.mark.parametrize("mode,traced", MODES)
def test_pause_in_a_branch_or_fork_lands_before_aggregation(mode, traced, pause_at):
    app = parallel(traced, pause_at)
    result = execute(app, {"log": [], "n": 0}, mode)

    # Every branch ran; the aggregation node didn't.
    assert result["log"] == ["fork"]
    assert app.status == "PAUSED"
    assert app.pause_source == f"node:{pause_at}"
    if traced:
        ran = {e.from_node for e in app.trace.edges_trace}
        assert {"a1", "a2", "b1"} <= ran and "agg" not in ran

    result = resume(app, mode)
    assert result["log"] == ["fork", "a1", "a2", "b1", "agg", "after"]
    assert app.status == "FINISHED"


@pytest.mark.parametrize("mode,traced", MODES)
def test_pause_in_a_nested_parallel_lands_before_the_top_aggregation(mode, traced):
    """START -> fork -> [inner -> [x, y] -> inner_agg, z] -> agg -> END; x pauses."""
    graph = OrkesGraph(State, traced=traced)
    graph.add_node("fork", step("fork"))
    graph.add_node("inner", step("inner"))
    graph.add_node("x", step("x", "deep"))
    graph.add_node("y", step("y"))
    graph.add_node("z", step("z"))

    def merge(name):
        def node(state, branch_results: Dict[str, State]):
            state["log"] = state["log"] + [name]
            return state
        return node

    graph.add_node("inner_agg", merge("inner_agg"))
    graph.add_node("agg", merge("agg"))
    graph.add_edge(graph.START, "fork")
    graph.add_parallel_edges("fork", ["inner", "z"], "agg")
    graph.add_parallel_edges("inner", ["x", "y"], "inner_agg")
    graph.add_edge("x", "inner_agg")
    graph.add_edge("y", "inner_agg")
    graph.add_edge("inner_agg", "agg")
    graph.add_edge("z", "agg")
    graph.add_edge("agg", graph.END)
    app = graph.compile()

    execute(app, {"log": [], "n": 0}, mode)
    assert app.status == "PAUSED"
    if traced:
        ran = [e.from_node for e in app.trace.edges_trace]
        assert "inner_agg" in ran and "z" in ran and "agg" not in ran

    result = resume(app, mode)
    assert result["log"] == ["fork", "agg"]
    assert app.status == "FINISHED"


# --- trace and sinks ---------------------------------------------------------

def test_paused_time_is_recorded_and_not_in_edge_times():
    app = linear(True, pause_at="a")
    app.run({"log": [], "n": 0})
    time.sleep(0.2)
    app.resume()

    assert app.trace.paused_time >= 0.2
    assert app.trace.elapsed_time >= app.trace.paused_time
    assert all(e.elapsed < 0.2 for e in app.trace.edges_trace)


class RecordingSink(TraceSink):
    def __init__(self):
        self.calls = []

    def on_run_start(self, trace):
        self.calls.append("start")

    def on_run_end(self, trace):
        self.calls.append(("end", trace.status))


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_sinks_see_one_run_across_a_pause(mode):
    sink = RecordingSink()
    app = linear(True, pause_at="a", sinks=[sink])
    execute(app, {"log": [], "n": 0}, mode)
    assert sink.calls == ["start"]             # a pause doesn't end the run
    resume(app, mode)
    assert sink.calls == ["start", ("end", "FINISHED")]


def test_resume_on_an_async_graph_needs_aresume():
    graph = OrkesGraph(State)

    async def a(state):
        pause("wait")
        return state

    graph.add_node("a", a)
    graph.add_node("b", step("b"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    app = graph.compile()

    asyncio.run(app.arun({"log": [], "n": 0}))
    with pytest.raises(RuntimeError, match="aresume"):
        app.resume()
    result = asyncio.run(app.aresume())
    assert result["log"] == ["b"]


def test_resume_from_inside_a_node_raises():
    graph = OrkesGraph(State)
    holder = {}

    def a(state):
        holder["app"].resume()
        return state

    graph.add_node("a", a)
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", graph.END)
    app = holder["app"] = graph.compile()
    with pytest.raises(RuntimeError, match="resume"):
        app.run({"log": [], "n": 0})


@pytest.mark.parametrize("mode,traced", MODES)
def test_a_new_run_after_a_pause_starts_clean(mode, traced):
    app = linear(traced, pause_at="a")
    execute(app, {"log": [], "n": 0}, mode)
    first_id = app.run_id

    app.graph_state = {}
    result = execute(app, {"log": [], "n": 0}, mode)
    assert result["log"] == ["a"]
    assert app.status == "PAUSED"
    assert app.run_id != first_id
    if traced:
        assert len(app.trace.pauses) == 1


@pytest.mark.parametrize("mode,traced", MODES)
def test_pause_then_error_in_the_same_node_fails(mode, traced):
    graph = OrkesGraph(State, traced=traced)

    def a(state):
        pause("look")
        raise ValueError("boom")

    graph.add_node("a", a)
    graph.add_node("b", step("b"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    app = graph.compile()
    with pytest.raises(ValueError):
        execute(app, {"log": [], "n": 0}, mode)

    assert app.status == "FAILED"
    assert app.pause_reason is None
    if traced:
        assert app.trace.status == "FAILED"
        assert app.trace.pauses[0]["ignored"] is True
    with pytest.raises(RuntimeError, match="needs a paused run"):
        resume(app, mode)
