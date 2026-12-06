"""Traces record what each step changed, not a full copy of the state.

1. An agent loop (llm -> tools -> llm ...) runs 400 turns with 2 KB
   messages. Each step records only the messages it added, so the trace
   stays small (a full copy per step made this trace about 650 MB).
2. state_at() rebuilds the state before any step: checked against the
   state every node actually received, across a parallel split and a
   pause where the caller edits the state before resuming.

The agent loop's trace is saved under traces/.
"""
import copy
import functools
import json
import time
from typing import Dict, List, TypedDict

from orkes.graph import OrkesGraph, state_at
from orkes.pilot import pause
from orkes.shared.schema import to_dict, to_json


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


def agent_loop_demo(turns=400):
    graph = OrkesGraph(Loop, name="agent_loop_size")
    graph.add_node("llm", llm)
    graph.add_node("tools", tools)
    graph.add_edge(graph.START, "llm")
    graph.add_conditional_edge("llm", lambda s: "done" if s["turns"] >= turns else "more",
                               {"more": "tools", "done": "END"}, max_passes=10_000)
    graph.add_edge("tools", "llm", max_passes=10_000)
    runner = graph.compile()

    print(f"== 1. agent loop, {turns} turns")
    start = time.perf_counter()
    runner.run({"history": [], "turns": 0})
    took = time.perf_counter() - start
    edges = runner.trace.edges_trace
    size = len(to_json(runner.trace).encode())
    biggest = max(len(json.dumps(to_dict(e), default=str)) for e in edges)
    print(f"steps           : {len(edges)}")
    print(f"run time        : {took * 1000:.0f} ms (traced)")
    print(f"trace size      : {size / 1e6:.2f} MB")
    print(f"largest step    : {biggest / 1024:.1f} KB (Watcher's per-field limit is 256 KB)")
    print(f"step 100 records: {list(edges[100].state_update)} -> "
          f"{len(edges[100].state_update.get('append', {}).get('history', []))} new message(s)")
    print(f"history at end  : {len(state_at(runner.trace, len(edges))['history'])} messages")
    runner.save_run_trace()
    print(f"saved to        : traces/trace_{runner.run_id}.json")


class Split(TypedDict):
    log: List[str]
    n: int


def replay_demo():
    print("\n== 2. state_at matches what every node received")
    seen = []

    def watch(fn):
        @functools.wraps(fn)          # keeps merge's two-parameter signature
        def node(*args):
            seen.append(copy.deepcopy(args[0]))
            return fn(*args)
        return node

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

    graph = OrkesGraph(Split, name="replay_demo")
    graph.add_node("fork", watch(fork))
    graph.add_node("a", watch(branch("a")))
    graph.add_node("b", watch(branch("b")))
    graph.add_node("merge", watch(merge))
    graph.add_edge(graph.START, "fork")
    graph.add_parallel_edges("fork", ["a", "b"], "merge")
    graph.add_edge("a", "merge")
    graph.add_edge("b", "merge")
    graph.add_edge("merge", graph.END)
    runner = graph.compile()

    runner.run({"log": [], "n": 0})
    print("paused          :", runner.status, "| reason:", runner.pause_reason)
    runner.graph_state["n"] = 10                     # the caller edits the state
    runner.resume()
    print("recorded edit   :", runner.trace.pauses[0]["state_edit"])

    edges = runner.trace.edges_trace
    order = sorted(range(len(edges)), key=lambda i: edges[i].edge_run_number)
    node_edges = [i for i in order if edges[i].from_node != "START"]
    for i, truth in zip(node_edges, seen):
        replayed = state_at(runner.trace, i)
        branch_name = edges[i].meta.get("branch", "-")
        print(f"  {edges[i].from_node:6s} branch={branch_name:2s} state before: {replayed}  "
              f"{'OK' if replayed == truth else 'MISMATCH'}")
    end = state_at(runner.trace, len(edges))
    print("end             :", end, "OK" if end == runner.trace.final_state else "MISMATCH")


if __name__ == "__main__":
    agent_loop_demo()
    replay_demo()
