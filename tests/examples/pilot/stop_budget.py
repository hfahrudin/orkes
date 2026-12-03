"""Stop a run from inside a node with orkes.pilot.stop().

1. A loop spends budget each step; when it runs out, the `spend` node calls
   stop(). The run ends as STOPPED, not FAILED.
2. A parallel split where one branch stops: the sibling branch and the
   aggregation node never run.

Each run's trace is saved under traces/.
"""
from typing import Dict, List, TypedDict

from orkes.graph.core import OrkesGraph
from orkes.pilot import stop


class AgentState(TypedDict):
    budget: int
    steps: List[str]


def spend(state: AgentState):
    state["budget"] -= 3
    state["steps"] = state["steps"] + [f"spent 3, {state['budget']} left"]
    if state["budget"] < 3:
        stop({"why": "budget exhausted", "left": state["budget"]})
    return state


def keep_going(state: AgentState) -> str:
    return "again"


def report(state: AgentState):
    state["steps"] = state["steps"] + ["report written"]
    return state


def budget_demo():
    graph = OrkesGraph(AgentState, name="budget_demo")
    graph.add_node("spend", spend)
    graph.add_node("report", report)
    graph.add_edge(graph.START, "spend")
    graph.add_conditional_edge("spend", keep_going, {"again": "spend", "done": "report"})
    graph.add_edge("report", "END")
    runner = graph.compile()

    state = runner.run({"budget": 10, "steps": []})
    runner.save_run_trace()

    print("== 1. stop from a node in a loop")
    print("status      :", runner.status)
    print("stop_reason :", runner.stop_reason)
    print("stop_source :", runner.stop_source)
    print("steps       :", state["steps"])
    print("trace       : status=%s error=%s failed_node=%s"
          % (runner.trace.status, runner.trace.error, runner.trace.failed_node))
    print("saved to    : traces/trace_%s.json" % runner.run_id)


class SplitState(TypedDict):
    log: List[str]


def log(name, should_stop=False):
    def node(state: SplitState):
        state["log"] = state["log"] + [name]
        if should_stop:
            stop(f"{name} found a problem")
        return state
    return node


def merge(state: SplitState, branch_results: Dict[str, SplitState]):
    state["log"] = state["log"] + ["merge"]
    return state


def parallel_demo():
    graph = OrkesGraph(SplitState, name="parallel_stop_demo")
    graph.add_node("fork", log("fork"))
    graph.add_node("check_a", log("check_a", should_stop=True))
    graph.add_node("check_b", log("check_b"))
    graph.add_node("merge", merge)
    graph.add_edge(graph.START, "fork")
    graph.add_parallel_edges("fork", ["check_a", "check_b"], "merge")
    graph.add_edge("check_a", "merge")
    graph.add_edge("check_b", "merge")
    graph.add_edge("merge", "END")
    runner = graph.compile()

    state = runner.run({"log": []})
    runner.save_run_trace()

    print("\n== 2. stop inside a parallel branch")
    print("status      :", runner.status, "| source:", runner.stop_source)
    print("state log   :", state["log"], "(check_b and merge never ran)")
    print("edges run   :", [e.from_node for e in runner.trace.edges_trace])
    print("saved to    : traces/trace_%s.json" % runner.run_id)


if __name__ == "__main__":
    budget_demo()
    parallel_demo()
