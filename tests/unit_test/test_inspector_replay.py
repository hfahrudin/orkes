"""The trace inspector page rebuilds the state before each step in the
browser. Its replay must give the same states as `orkes.graph.state_at()`.

The page's replay code is run in Node.js; those tests are skipped if `node`
isn't installed.
"""
import copy
import json
import re
import shutil
import subprocess
from typing import Any, Dict, List, TypedDict

import pytest

from orkes.graph import OrkesGraph, state_at
from orkes.pilot import pause
from orkes.shared.schema import to_dict, to_json
from orkes.visualizer.generator import TraceInspector

from test_trace_state import INITIAL, Capture, parallel_graph, pausing_graph

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="needs Node.js")


def page_replay(trace) -> List[Dict]:
    """Runs the page's replay on a trace; returns, for every index up to
    len(edges), `{state, paused}`, computed twice to catch a replay that
    changes the recorded values."""
    data = json.loads(to_json(trace))
    page = TraceInspector().generate_html(data)
    replay_data = re.search(r"const REPLAY = (.*?);\n", page, re.S).group(1)
    code = re.search(r"// --- replay:.*?// --- end replay ---", page, re.S).group(0)
    script = f"""
const REPLAY = {replay_data};
{code}
const out = [];
for (let round = 0; round < 2; round++) {{
    out.push([]);
    for (let i = 0; i <= REPLAY.edges.length; i++) {{
        const b = stateBefore(i);
        out[round].push({{ state: b.state, paused: b.edits.length }});
    }}
}}
process.stdout.write(JSON.stringify(out));
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
    first, second = json.loads(result.stdout)
    assert first == second, "the replay changed the recorded values"
    return first


def check_against_state_at(trace):
    """The page and state_at() agree at every edge and at the end."""
    replayed = page_replay(trace)
    saved = json.loads(to_json(trace))
    for i, got in enumerate(replayed):
        assert got["state"] == json.loads(to_json(state_at(saved, i))), f"edge {i}"
    return replayed


class Loop(TypedDict):
    history: List[Dict]
    turns: int
    plan: Any


def agent_loop(turns: int):
    """A loop that appends in place, and every few turns replaces or trims
    the list (a set of the whole list)."""
    graph = OrkesGraph(Loop)

    def llm(state):
        state["history"].append({"role": "assistant", "turn": state["turns"]})
        state["turns"] += 1
        if state["turns"] % 4 == 0:
            state["history"] = state["history"][-2:]       # compaction: a set
        if state["turns"] % 3 == 0:
            state["plan"] = {"step": state["turns"]}
        return state

    def tools(state):
        state["history"].append({"role": "tool"})
        if state["turns"] == 5:
            del state["plan"]
        return state

    graph.add_node("llm", llm)
    graph.add_node("tools", tools)
    graph.add_edge(graph.START, "llm")
    graph.add_conditional_edge("llm", lambda s: "done" if s["turns"] >= turns else "more",
                               {"more": "tools", "done": "END"}, max_passes=1000)
    graph.add_edge("tools", "llm", max_passes=1000)
    return graph.compile()


@needs_node
def test_agent_loop():
    app = agent_loop(12)
    app.run({"history": [], "turns": 0, "plan": None})
    check_against_state_at(app.trace)


@needs_node
@pytest.mark.parametrize("nested", [False, True])
def test_parallel_branches(nested):
    app = parallel_graph(Capture(), nested)
    app.run(copy.deepcopy(INITIAL))
    check_against_state_at(app.trace)


@needs_node
def test_parallel_fork_inside_a_loop():
    """A second fork from the same path starts its branches fresh."""
    class S(TypedDict):
        log: List[str]
        rounds: int

    graph = OrkesGraph(S)

    def fork(state):
        state["rounds"] += 1
        return state

    def branch(name):
        def node(state):
            state["log"].append(f"{name}{state['rounds']}")
            return state
        return node

    def merge(state, results):
        state["log"] = state["log"] + sorted(x for r in results.values() for x in r["log"][len(state["log"]):])
        return state

    graph.add_node("fork", fork)
    graph.add_node("x", branch("x"))
    graph.add_node("y", branch("y"))
    graph.add_node("merge", merge)
    graph.add_edge(graph.START, "fork")
    graph.add_parallel_edges("fork", ["x", "y"], "merge", max_passes=10)
    graph.add_edge("x", "merge", max_passes=10)
    graph.add_edge("y", "merge", max_passes=10)
    graph.add_conditional_edge("merge", lambda s: "again" if s["rounds"] < 3 else "done",
                               {"again": "fork", "done": "END"}, max_passes=10)
    app = graph.compile()
    app.run({"log": [], "rounds": 0})
    check_against_state_at(app.trace)


@needs_node
def test_edits_while_paused():
    app = pausing_graph(Capture())
    app.run(copy.deepcopy(INITIAL))
    app.graph_state["log"].append("edited")
    app.graph_state["n"] = 7
    app.resume()

    replayed = check_against_state_at(app.trace)
    after = app.trace.pauses[0]["after_edge"]
    paused_at = [i for i, e in enumerate(app.trace.edges_trace) if e.edge_run_number == after + 1]
    assert [replayed[i]["paused"] for i in range(len(replayed))] == [
        1 if i in paused_at else 0 for i in range(len(replayed))
    ]


@needs_node
def test_still_paused_run():
    """A run still paused: the end state is the state at the pause."""
    app = pausing_graph(Capture())
    app.run(copy.deepcopy(INITIAL))
    check_against_state_at(app.trace)


@needs_node
def test_truncated_values():
    app = agent_loop(3)
    app.trace_limit = 40
    app.run({"history": [], "turns": 0, "plan": "p" * 100})
    replayed = check_against_state_at(app.trace)
    assert replayed[0]["state"]["plan"]["_truncated"] is True


def test_page_carries_each_change_once():
    """Edges point into the replay data by index instead of each carrying
    their change; a parallel edge becomes one Vis.js edge per target."""
    app = parallel_graph(Capture())
    app.run(copy.deepcopy(INITIAL))
    data = to_dict(app.trace)
    inspector = TraceInspector()
    edges = inspector._process_edges(data["edges_trace"])
    replay = inspector._replay_data(data)

    assert all("state_update" not in e for e in edges)
    assert len(replay["edges"]) == len(data["edges_trace"])
    for edge in edges:
        assert replay["edges"][edge["trace_index"]]["update"] == data["edges_trace"][edge["trace_index"]]["state_update"]
    parallel = [e for e in edges if data["edges_trace"][e["trace_index"]]["edge_type"] == "__parallel__"]
    assert sorted(e["to"] for e in parallel) == ["x", "y"]
    assert len({e["id"] for e in edges}) == len(edges)
    assert {e.get("branch") for e in edges} == {None, "x", "y"}


def test_start_and_end_nodes_are_marked():
    app = pausing_graph(Capture())
    app.run(copy.deepcopy(INITIAL))
    app.resume()
    nodes = TraceInspector()._process_nodes(to_dict(app.trace)["nodes_trace"])
    kinds = {n["id"]: n["node_type"] for n in nodes}
    assert kinds["START"] == "start_node" and kinds["END"] == "end_node"
