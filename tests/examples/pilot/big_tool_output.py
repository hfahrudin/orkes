"""A tool returns 5 MB: the trace records a short marker, the run keeps it all.

An agent loop reads files; one of them is a 5 MB log. Each recorded value is
limited to trace_limit (256 KB by default), so the trace stays small and the
nodes still see the whole file.

1. The run: what the state holds vs what the trace recorded, and the warning.
2. The same run with trace_limit=None, for comparison.
3. state_at() shows the marker in the replayed state, and later steps are
   still recorded normally.
"""
import logging
from typing import Dict, List, TypedDict

from orkes.graph import OrkesGraph, is_truncated, state_at
from orkes.shared.schema import to_json

logging.basicConfig(level=logging.WARNING, format="  log: %(message)s")

FILES = {"README.md": "# demo\n" * 300, "app.log": "ERROR timeout\n" * 400_000, "main.py": "print('hi')\n" * 200}


class Agent(TypedDict):
    history: List[Dict[str, str]]
    todo: List[str]


def plan(state: Agent):
    path = state["todo"].pop(0)
    state["history"].append({"role": "assistant", "content": f"read {path}"})
    return state


def read_file(state: Agent):
    path = state["history"][-1]["content"].split()[-1]
    state["history"].append({"role": "tool", "name": path, "content": FILES[path]})
    return state


def build(**kw):
    graph = OrkesGraph(Agent, name="big_tool_output", **kw)
    graph.add_node("plan", plan)
    graph.add_node("read_file", read_file)
    graph.add_edge(graph.START, "plan")
    graph.add_edge("plan", "read_file", max_passes=10)
    graph.add_conditional_edge("read_file", lambda s: "more" if s["todo"] else "done",
                               {"more": "plan", "done": "END"}, max_passes=10)
    return graph.compile()


def start():
    return {"history": [], "todo": ["README.md", "app.log", "main.py"]}


if __name__ == "__main__":
    print("== 1. default trace_limit (256 KB)")
    runner = build()
    result = runner.run(start())
    log = next(m for m in result["history"] if m.get("name") == "app.log")
    print(f"  state  : app.log is {len(log['content']) / 2**20:.1f} MB, whole")
    for edge in sorted(runner.trace.edges_trace, key=lambda e: e.edge_run_number):
        for item in edge.state_update.get("append", {}).get("history", []):
            if item["role"] == "tool":
                content = item["content"]
                shown = (f"truncated marker: size {content['size'] / 2**20:.1f} MB, "
                         f"preview {content['preview'][:20]!r}...") if is_truncated(content) \
                    else f"{len(content) / 1024:.1f} KB, as is"
                print(f"  trace  : {item['name']:9s} -> {shown}")
    print(f"  trace file: {len(to_json(runner.trace).encode()) / 2**20:.2f} MB")

    print("\n== 2. trace_limit=None")
    full = build(trace_limit=None)
    full.run(start())
    print(f"  trace file: {len(to_json(full.trace).encode()) / 2**20:.2f} MB")

    print("\n== 3. state_at replays with the marker in place")
    end = state_at(runner.trace, len(runner.trace.edges_trace))
    for message in end["history"]:
        content = message["content"]
        print(f"  {message['role']:9s} {'<truncated>' if is_truncated(content) else content[:24].strip()!r}")
