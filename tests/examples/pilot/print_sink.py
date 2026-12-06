"""Watch a run's trace hooks across pauses with a sink that prints each one.

A sink is told when a run starts, after every edge, when it pauses, when it
resumes, and once when it ends. A pause doesn't end the run: on_run_end
arrives only when the run finishes, fails or stops.

1. A run pauses twice and finishes: every hook, in order.
2. A background agent: the run lives on its own thread, on_run_pause is the
   notification, and the caller resumes it from the main thread.
3. A run is paused, then stopped. With auto_save_trace the trace file is
   written at the pause and again at the end; the inspector page shows the
   stop, who stopped it, and the pause.
"""
import queue
import threading
from typing import List, TypedDict

from orkes.exporters import TraceSink
from orkes.graph.core import OrkesGraph
from orkes.pilot import pause


class State(TypedDict):
    log: List[str]


class PrintSink(TraceSink):
    def on_run_start(self, trace):
        print(f"  on_run_start   status={trace.status}")

    def on_edge(self, edge_trace):
        print(f"  on_edge        {edge_trace.from_node} -> {edge_trace.to_node}")

    def on_run_pause(self, trace):
        print(f"  on_run_pause   status={trace.status} reason={trace.pause_reason!r} "
              f"source={trace.pause_source} state so far={trace.final_state['log']}")

    def on_run_resume(self, trace):
        print(f"  on_run_resume  status={trace.status}")

    def on_run_end(self, trace):
        extra = f" stop_reason={trace.stop_reason!r} stop_source={trace.stop_source}" if trace.status == "STOPPED" else ""
        print(f"  on_run_end     status={trace.status}{extra} paused_time={trace.paused_time:.2f}s")


def step(name, pause_reason=None):
    def node(state: State):
        state["log"] = state["log"] + [name]
        if pause_reason is not None:
            pause(pause_reason)
        return state
    return node


def build(sinks, name, pauses):
    graph = OrkesGraph(State, name=name, trace_sinks=sinks)
    for node in ["plan", "act", "report"]:
        graph.add_node(node, step(node, pauses.get(node)))
    graph.add_edge(graph.START, "plan")
    graph.add_edge("plan", "act")
    graph.add_edge("act", "report")
    graph.add_edge("report", "END")
    return graph.compile()


def hooks_in_order():
    print("== 1. two pauses, then finish")
    runner = build([PrintSink()], "print_sink_demo", {"plan": "check the plan", "act": "check the result"})
    runner.run({"log": []})
    print("  -- caller resumes")
    runner.resume()
    print("  -- caller resumes")
    runner.resume()
    print("status:", runner.status)


class Notify(TraceSink):
    """Puts each pause on a queue the caller reads."""

    def __init__(self):
        self.pauses = queue.Queue()

    def on_run_pause(self, trace):
        self.pauses.put(trace.pause_reason)

    def on_run_end(self, trace):
        self.pauses.put(None)


def background_agent():
    print("\n== 2. agent on its own thread, resumed when it pauses")
    notify = Notify()
    runner = build([PrintSink(), notify], "background_agent_demo", {"plan": "approve the plan?"})
    agent = threading.Thread(target=runner.run, args=({"log": []},))
    agent.start()

    while (reason := notify.pauses.get(timeout=5)) is not None:
        print(f"  -- main thread got the pause: {reason!r}; approving and resuming")
        runner.resume()                       # on this thread, once the agent's run() handed back
    agent.join()
    print("status:", runner.status, "| log:", runner.graph_state["log"])


def paused_then_stopped():
    print("\n== 3. paused, then stopped; trace file and inspector")
    runner = build([PrintSink()], "paused_then_stopped_demo", {"act": "spend more budget?"})
    runner.auto_save_trace = True
    runner.run({"log": []})
    path = f"{runner.traces_dir}/trace_{runner.run_id}.json"
    print(f"  trace written at the pause: {path} (status PAUSED)")
    runner.stop("over budget")
    print(f"  trace rewritten at the end: {path} (status {runner.trace.status})")
    runner.visualize_trace()
    print(f"  inspector: {runner.traces_dir}/trace_{runner.run_id}_inspector.html")


if __name__ == "__main__":
    hooks_in_order()
    background_agent()
    paused_then_stopped()
