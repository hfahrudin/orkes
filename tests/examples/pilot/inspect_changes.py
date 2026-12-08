"""The trace inspector shows what each step changed and the state before it.

Writes two inspector pages under traces/ and prints their paths:

1. An agent loop (llm -> tools -> llm ...) of 400 turns. Click an edge, or
   use the arrow keys / the < > buttons in the inspector header to step
   through the run: "What llm changed" shows the one message the step added;
   "State before llm" lists each key with its size, and a key opens to show
   its value. START shows the initial state, END the final state.
2. A parallel split whose fork asks to pause. A pause asked for inside a
   split takes effect once the branches are done, before merge; the caller
   edits the state, then resumes. Merge's step shows "Paused before this
   step" with the edit; branch steps say which branch they ran in and show
   the branch's own state.

The page rebuilds each state in the browser from the recorded changes, the
same way state_at() does, so the page grows with the run, not its square.
"""
import os
from typing import Dict, List, TypedDict

from orkes.graph import OrkesGraph, state_at
from orkes.pilot import pause


class Loop(TypedDict):
    history: List[Dict]
    turns: int


def llm(state: Loop):
    state["history"].append({"role": "assistant", "content": f"turn {state['turns']} " + "x" * 2000})
    state["turns"] += 1
    return state


def tools(state: Loop):
    state["history"].append({"role": "tool", "content": "y" * 2000})
    return state


def agent_loop(turns=400):
    graph = OrkesGraph(Loop, name="inspect_agent_loop")
    graph.add_node("llm", llm)
    graph.add_node("tools", tools)
    graph.add_edge(graph.START, "llm")
    graph.add_conditional_edge("llm", lambda s: "done" if s["turns"] >= turns else "more",
                               {"more": "tools", "done": "END"}, max_passes=10_000)
    graph.add_edge("tools", "llm", max_passes=10_000)
    runner = graph.compile()
    runner.run({"history": [], "turns": 0})
    return runner


class Split(TypedDict):
    log: List[str]
    n: int


def paused_split():
    def fork(state):
        state["log"].append("fork")
        pause("check before merging")
        return state

    def branch(name):
        def node(state):
            state["log"].append(name)
            state["n"] += 1
            return state
        return node

    def merge(state, branch_results):
        state["log"] = state["log"] + [x for r in branch_results.values() for x in r["log"] if x != "fork"]
        state["n"] += sum(r["n"] for r in branch_results.values())
        return state

    graph = OrkesGraph(Split, name="inspect_paused_split")
    graph.add_node("fork", fork)
    graph.add_node("a", branch("a"))
    graph.add_node("b", branch("b"))
    graph.add_node("merge", merge)
    graph.add_edge(graph.START, "fork")
    graph.add_parallel_edges("fork", ["a", "b"], "merge")
    graph.add_edge("a", "merge")
    graph.add_edge("b", "merge")
    graph.add_edge("merge", graph.END)
    runner = graph.compile()

    runner.run({"log": [], "n": 0})
    runner.graph_state["n"] = 10                     # the caller edits the state while paused
    runner.resume()
    return runner


def show(title, runner):
    runner.visualize_trace()
    page = os.path.join(runner.traces_dir, f"trace_{runner.run_id}_inspector.html")
    edges = runner.trace.edges_trace
    print(f"== {title}")
    print(f"status          : {runner.status}")
    print(f"steps           : {len(edges)}")
    print(f"page size       : {os.path.getsize(page) / 1e6:.2f} MB")
    print(f"final state keys: {sorted(state_at(runner.trace, len(edges)))}")
    print(f"open            : {os.path.abspath(page)}\n")


if __name__ == "__main__":
    show("1. agent loop, 400 turns", agent_loop())
    show("2. parallel split, paused and edited", paused_split())
