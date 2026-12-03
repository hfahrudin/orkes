"""Pause a run from inside a node with orkes.pilot.pause(), then resume it.

1. A writer drafts a plan and pauses for review. The caller reads the draft,
   edits the state, and resumes; the run continues from the next node.
2. A loop that pauses on every pass: each resume continues the same run, so
   the edge's max_passes limit still counts every pass.
3. A pause inside a parallel branch waits for every branch, then lands before
   the merge node.

Each run's trace is saved under traces/.
"""
from typing import Dict, List, TypedDict

from orkes.graph.core import OrkesGraph
from orkes.pilot import pause


class PlanState(TypedDict):
    plan: List[str]
    approved_by: str
    log: List[str]


def draft(state: PlanState):
    state["plan"] = ["delete old logs", "restart server", "notify team"]
    state["log"] = state["log"] + ["drafted"]
    pause({"ask": "review the plan", "steps": len(state["plan"])})
    return state


def execute(state: PlanState):
    state["log"] = state["log"] + [f"ran: {step}" for step in state["plan"]]
    return state


def report(state: PlanState):
    state["log"] = state["log"] + [f"approved by {state['approved_by']}"]
    return state


def review_demo():
    graph = OrkesGraph(PlanState, name="review_demo")
    graph.add_node("draft", draft)
    graph.add_node("execute", execute)
    graph.add_node("report", report)
    graph.add_edge(graph.START, "draft")
    graph.add_edge("draft", "execute")
    graph.add_edge("execute", "report")
    graph.add_edge("report", "END")
    runner = graph.compile()

    print("== 1. pause for review, edit, resume")
    state = runner.run({"plan": [], "approved_by": "", "log": []})
    print("status       :", runner.status)
    print("pause_reason :", runner.pause_reason)
    print("pause_source :", runner.pause_source)
    print("plan so far  :", state["plan"])

    # The reviewer drops the risky step and signs off.
    runner.graph_state["plan"] = [s for s in state["plan"] if s != "restart server"]
    runner.graph_state["approved_by"] = "alice"

    state = runner.resume()
    runner.save_run_trace()
    print("after resume :", runner.status)
    print("log          :", state["log"])
    print("saved to     : traces/trace_%s.json" % runner.run_id)


class LoopState(TypedDict):
    n: int


def work(state: LoopState):
    state["n"] += 1
    pause(f"pass {state['n']} done")
    return state


def loop_demo():
    graph = OrkesGraph(LoopState, name="loop_pause_demo")
    graph.add_node("work", work)
    graph.add_edge(graph.START, "work")
    graph.add_conditional_edge(
        "work", lambda s: "again", {"again": "work", "done": "END"}, max_passes=3,
    )
    runner = graph.compile()

    print("\n== 2. max_passes holds across resumes (limit 3)")
    runner.run({"n": 0})
    try:
        while runner.status == "PAUSED":
            print("paused       :", runner.pause_reason, "-> resume")
            runner.resume()
    except RuntimeError as e:
        print("stopped by   :", str(e).split(".")[0])
    print("status       :", runner.status, "| passes run:", runner.graph_state["n"])


class SplitState(TypedDict):
    log: List[str]


def log(name, should_pause=False):
    def node(state: SplitState):
        state["log"] = state["log"] + [name]
        if should_pause:
            pause(f"{name} wants a look")
        return state
    return node


def merge(state: SplitState, branch_results: Dict[str, SplitState]):
    state["log"] = state["log"] + ["merge"]
    return state


def parallel_demo():
    graph = OrkesGraph(SplitState, name="parallel_pause_demo")
    graph.add_node("fork", log("fork"))
    graph.add_node("check_a", log("check_a", should_pause=True))
    graph.add_node("check_b", log("check_b"))
    graph.add_node("merge", merge)
    graph.add_edge(graph.START, "fork")
    graph.add_parallel_edges("fork", ["check_a", "check_b"], "merge")
    graph.add_edge("check_a", "merge")
    graph.add_edge("check_b", "merge")
    graph.add_edge("merge", "END")
    runner = graph.compile()

    print("\n== 3. pause inside a parallel branch")
    runner.run({"log": []})
    print("status       :", runner.status, "| source:", runner.pause_source)
    print("edges run    :", [e.from_node for e in runner.trace.edges_trace], "(merge not yet)")
    state = runner.resume()
    runner.save_run_trace()
    print("after resume :", runner.status, "| log:", state["log"])
    print("saved to     : traces/trace_%s.json" % runner.run_id)


if __name__ == "__main__":
    review_demo()
    loop_demo()
    parallel_demo()
