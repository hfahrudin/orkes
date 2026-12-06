"""Traces record what each step changed (`state_update`), and `state_at`
rebuilds the state before any step.

The reference for every check is the state each node actually received,
captured inside the node, so replay is compared with the truth, not with
another computation of it.
"""
import asyncio
import copy
import functools
import json
import threading
from typing import Any, Dict, List, TypedDict

import pytest

from orkes.exporters import TraceSink
from orkes.graph import OrkesGraph, state_at
from orkes.pilot import pause
from orkes.shared.schema import to_dict, to_json


class State(TypedDict):
    log: List[str]
    n: int
    data: Any


def execute(app, state, mode):
    if mode == "sync":
        return app.run(state)
    return asyncio.run(app.arun(state))


def resume(app, mode):
    if mode == "sync":
        return app.resume()
    return asyncio.run(app.aresume())


class Capture:
    """Wraps node functions to record the state each call received, in order."""

    def __init__(self):
        self.seen = []

    def __call__(self, fn):
        @functools.wraps(fn)        # keeps the signature: aggregation nodes take two parameters
        def node(*args):
            self.seen.append(copy.deepcopy(args[0]))
            return fn(*args)
        return node


def check_replay(app, capture, initial):
    """Every edge's replayed state equals what its node received; the end
    equals final_state."""
    trace = app.trace
    order = sorted(range(len(trace.edges_trace)), key=lambda i: trace.edges_trace[i].edge_run_number)
    node_edges = [i for i in order if trace.edges_trace[i].from_node != "START"]
    assert len(node_edges) == len(capture.seen)
    for i, seen in zip(node_edges, capture.seen):
        assert state_at(trace, i) == seen, f"edge {i} ({trace.edges_trace[i].from_node})"
    for i in order:
        if trace.edges_trace[i].from_node == "START":
            assert state_at(trace, i) == initial
    assert state_at(trace, len(trace.edges_trace)) == trace.final_state
    # Same from the saved JSON.
    saved = json.loads(to_json(trace))
    for i in range(len(trace.edges_trace) + 1):
        assert state_at(saved, i) == json.loads(to_json(state_at(trace, i)))


MODES = ["sync", "async"]
INITIAL = {"log": [], "n": 0, "data": {"k": [1]}}


# --- Graph shapes -----------------------------------------------------------

@pytest.mark.parametrize("mode", MODES)
def test_linear_with_every_kind_of_change(mode):
    cap = Capture()
    graph = OrkesGraph(State)

    def a(state):
        state["log"].append("a")              # append in place
        state["data"]["k"].append(2)          # nested, in place
        return state

    def b(state):
        return {"n": True, "log": state["log"] + ["b"]}   # 0 -> True, new list

    def c(state):
        state["log"][0] = "edited"            # earlier item, in place
        state["data"] = {"other": float("nan")}
        return state

    def d(state):
        state["log"] = state["log"][1:]       # truncate
        state["log"].insert(0, "front")       # insert at the front
        return state

    for name, fn in [("a", a), ("b", b), ("c", c), ("d", d)]:
        graph.add_node(name, cap(fn))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", "c")
    graph.add_edge("c", "d")
    graph.add_edge("d", graph.END)
    app = graph.compile()

    execute(app, copy.deepcopy(INITIAL), mode)

    edges = app.trace.edges_trace
    assert edges[0].state_update == {}                                   # START changes nothing
    assert edges[1].state_update == {"append": {"log": ["a"]}, "set": {"data": {"k": [1, 2]}}}
    assert edges[2].state_update == {"set": {"n": True}, "append": {"log": ["b"]}}
    # NaN never equals itself, so replay can't be compared with ==; check the rest.
    final = state_at(app.trace, len(edges))
    assert final["log"] == ["front", "b"] and final["n"] is True
    assert app.trace.initial_state == INITIAL


@pytest.mark.parametrize("mode", MODES)
def test_conditional_loop(mode):
    cap = Capture()
    graph = OrkesGraph(State)

    def step(state):
        state["log"].append(f"pass {state['n']}")
        state["n"] += 1
        return state

    graph.add_node("step", cap(step))
    graph.add_edge(graph.START, "step")
    graph.add_conditional_edge("step", lambda s: "more" if s["n"] < 5 else "done",
                               {"more": "step", "done": "END"})
    app = graph.compile()
    execute(app, copy.deepcopy(INITIAL), mode)
    check_replay(app, cap, INITIAL)


def parallel_graph(cap, nested=False):
    graph = OrkesGraph(State)

    def fork(state):
        state["log"].append("fork")
        state["n"] = 10
        return state

    def branch(name):
        def node(state):
            state["log"].append(name)
            state["n"] += 1
            return state
        return node

    def merge(state, branch_results):
        state["log"] = state["log"] + sorted(x for r in branch_results.values() for x in r["log"] if x != "fork")
        state["n"] = sum(r["n"] for r in branch_results.values())
        return state

    graph.add_node("fork", cap(fork))
    graph.add_node("x", cap(branch("x")))
    graph.add_node("merge", cap(merge))
    graph.add_node("after", cap(branch("after")))
    graph.add_edge(graph.START, "fork")
    if nested:
        graph.add_node("inner_fork", cap(branch("inner_fork")))
        graph.add_node("y1", cap(branch("y1")))
        graph.add_node("y2", cap(branch("y2")))
        graph.add_node("inner_merge", cap(merge))
        graph.add_parallel_edges("fork", ["x", "inner_fork"], "merge")
        graph.add_parallel_edges("inner_fork", ["y1", "y2"], "inner_merge")
        graph.add_edge("y1", "inner_merge")
        graph.add_edge("y2", "inner_merge")
        graph.add_edge("inner_merge", "merge")
    else:
        graph.add_node("y", cap(branch("y")))
        graph.add_parallel_edges("fork", ["x", "y"], "merge")
        graph.add_edge("y", "merge")
    graph.add_edge("x", "merge")
    graph.add_edge("merge", "after")
    graph.add_edge("after", graph.END)
    return graph.compile()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("nested", [False, True])
def test_parallel_branches(mode, nested):
    cap = Capture()
    app = parallel_graph(cap, nested)
    execute(app, copy.deepcopy(INITIAL), mode)

    branches = {e.meta.get("branch") for e in app.trace.edges_trace}
    assert ({None, "x", "y"} if not nested else {None, "x", "inner_fork", "inner_fork/y1", "inner_fork/y2"}) == branches
    check_replay(app, cap, INITIAL)


# --- Pauses -----------------------------------------------------------------

def pausing_graph(cap):
    graph = OrkesGraph(State)

    def a(state):
        state["log"].append("a")
        pause("look")
        return state

    def b(state):
        state["log"].append("b")
        return state

    graph.add_node("a", cap(a))
    graph.add_node("b", cap(b))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    return graph.compile()


@pytest.mark.parametrize("mode", MODES)
def test_edit_while_paused_is_recorded(mode):
    cap = Capture()
    app = pausing_graph(cap)
    execute(app, copy.deepcopy(INITIAL), mode)
    app.graph_state["log"].append("edited")
    app.graph_state["n"] = 7
    resume(app, mode)

    taken = [p for p in app.trace.pauses if not p["ignored"]]
    assert taken[0]["state_edit"] == {"append": {"log": ["edited"]}, "set": {"n": 7}}
    assert taken[0]["after_edge"] == 2
    check_replay(app, cap, INITIAL)


def test_pause_without_edit_has_no_state_edit():
    app = pausing_graph(Capture())
    app.run(copy.deepcopy(INITIAL))
    app.resume()
    assert "state_edit" not in app.trace.pauses[0]


@pytest.mark.parametrize("how", ["stop", "supersede"])
def test_edit_then_stop_while_paused(how):
    app = pausing_graph(Capture())
    app.run(copy.deepcopy(INITIAL))
    app.graph_state["log"].append("edited")
    trace = app.trace
    if how == "stop":
        app.stop()
    else:
        app.run(copy.deepcopy(INITIAL))
    assert trace.status == "STOPPED"
    assert trace.final_state["log"] == ["a", "edited"]
    assert state_at(trace, len(trace.edges_trace)) == trace.final_state


def test_resume_and_stop_racing_with_an_edit():
    for _ in range(20):
        app = pausing_graph(Capture())
        app.run(copy.deepcopy(INITIAL))
        app.graph_state["n"] = 42
        barrier = threading.Barrier(2)

        def go(action):
            barrier.wait()
            try:
                action()
            except RuntimeError:
                pass                      # resume() lost to stop()

        threads = [threading.Thread(target=go, args=(app.resume,)),
                   threading.Thread(target=go, args=(app.stop,))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert app.trace.status in ("FINISHED", "STOPPED")
        assert app.trace.final_state["n"] == 42
        assert state_at(app.trace, len(app.trace.edges_trace)) == app.trace.final_state


# --- Changes outside nodes, odd values, failures ----------------------------

def linear_ab(sinks=None, a=None, b=None):
    graph = OrkesGraph(State, trace_sinks=sinks)

    def default(name):
        def node(state):
            state["log"].append(name)
            return state
        return node

    graph.add_node("a", a or default("a"))
    graph.add_node("b", b or default("b"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    return graph.compile()


def test_a_change_between_edges_lands_in_the_next_update():
    class Meddle(TraceSink):
        runner = None

        def on_edge(self, edge_trace):
            if edge_trace.from_node == "a":
                self.runner.graph_state["n"] = 99

    sink = Meddle()
    app = linear_ab([sink])
    sink.runner = app
    app.run(copy.deepcopy(INITIAL))

    assert app.trace.edges_trace[2].state_update["set"] == {"n": 99}
    assert state_at(app.trace, len(app.trace.edges_trace)) == app.trace.final_state


def test_a_recorded_update_does_not_change_later():
    def a(state):
        state["data"] = {"items": [1]}
        return state

    def b(state):
        state["data"]["items"].append(2)       # same dict a set, changed in place
        return state

    app = linear_ab(a=a, b=b)
    app.run(copy.deepcopy(INITIAL))
    assert app.trace.edges_trace[1].state_update == {"set": {"data": {"items": [1]}}}
    assert app.trace.edges_trace[2].state_update == {"set": {"data": {"items": [1, 2]}}}


class Fuzzy:
    """Like a numpy array: `==` doesn't return a bool."""

    def __init__(self, v):
        self.v = v

    def __eq__(self, other):
        return [self.v == getattr(other, "v", None)]

    def __repr__(self):
        return f"Fuzzy({self.v})"


def test_values_that_cant_be_compared_or_copied_are_recorded_every_step():
    lock = threading.Lock()                      # can't be deep-copied

    def a(state):
        state["data"] = {"lock": lock, "fuzzy": Fuzzy(1)}
        return state

    app = linear_ab(a=a)
    app.run(copy.deepcopy(INITIAL))
    # Unknown whether they changed, so `b`'s step records them again.
    assert "data" in app.trace.edges_trace[2].state_update["set"]
    assert state_at(app.trace, 3)["data"]["lock"] is lock
    assert state_at(app.trace, 3)["log"] == ["b"]


@pytest.mark.parametrize("mode", MODES)
def test_a_failing_node_keeps_replay_consistent(mode):
    def b(state):
        state["log"].append("half done")
        raise ValueError("boom")

    app = linear_ab(b=b)
    with pytest.raises(ValueError):
        execute(app, copy.deepcopy(INITIAL), mode)
    assert app.trace.status == "FAILED"
    assert app.trace.edges_trace[2].state_update == {"append": {"log": ["half done"]}}
    assert state_at(app.trace, len(app.trace.edges_trace)) == app.trace.final_state


def test_untraced_runs_record_nothing():
    graph = OrkesGraph(State, traced=False)
    graph.add_node("a", lambda s: {"n": 1})
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", graph.END)
    app = graph.compile()
    assert app.run(copy.deepcopy(INITIAL))["n"] == 1
    assert app._reference is None


def test_state_at_index_out_of_range():
    app = linear_ab()
    app.run(copy.deepcopy(INITIAL))
    with pytest.raises(IndexError):
        state_at(app.trace, 4)
    with pytest.raises(IndexError):
        state_at(app.trace, -1)


def test_state_at_returns_a_copy():
    app = linear_ab()
    app.run(copy.deepcopy(INITIAL))
    state_at(app.trace, 3)["log"].append("mine")
    assert state_at(app.trace, 3)["log"] == ["a", "b"]


# --- Size -------------------------------------------------------------------

def test_agent_loop_trace_stays_small():
    """400 turns of 2 KB messages: the old full snapshots were ~650 MB."""
    class Loop(TypedDict):
        history: List[Dict]
        turns: int

    def llm(state):
        state["history"].append({"role": "assistant", "content": "x" * 2000})
        state["turns"] += 1
        return state

    def tools(state):
        state["history"] = state["history"] + [{"role": "tool", "content": "y" * 2000}]
        return state

    graph = OrkesGraph(Loop)
    graph.add_node("llm", llm)
    graph.add_node("tools", tools)
    graph.add_edge(graph.START, "llm")
    graph.add_conditional_edge("llm", lambda s: "done" if s["turns"] >= 400 else "more",
                               {"more": "tools", "done": "END"}, max_passes=1000)
    graph.add_edge("tools", "llm", max_passes=1000)
    app = graph.compile()
    app.run({"history": [], "turns": 0})

    size = len(to_json(app.trace).encode())
    biggest = max(len(json.dumps(to_dict(e))) for e in app.trace.edges_trace)
    assert size < 5 * 1024 * 1024
    assert biggest < 256 * 1024
    assert len(state_at(app.trace, len(app.trace.edges_trace))["history"]) == 799
