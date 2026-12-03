"""Control a run from outside the graph with runner.stop(), pause() and resume().

orkes starts no threads of its own: run() blocks the thread that calls it, so
whatever stops or pauses the run lives on another thread (a timer, a web
handler, a worker pool) and calls the runner's methods. They are safe from
any thread and return at once; the run reacts before its next node.

1. A timer stops a slow loop after 0.3s.
2. Another thread pauses a run (an operator hold); the main thread resumes it.
3. A paused run is stopped instead of resumed.
4. Calling run() on a paused runner ends the old run first ("superseded").
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TypedDict

from orkes.exporters import TraceSink
from orkes.graph.core import OrkesGraph
from orkes.pilot import pause


class State(TypedDict):
    n: int


def slow_step(state: State):
    time.sleep(0.05)                          # stands in for an LLM or tool call
    state["n"] += 1
    return state


def loop_graph(name):
    graph = OrkesGraph(State, name=name)
    graph.add_node("step", slow_step)
    graph.add_edge(graph.START, "step")
    graph.add_conditional_edge(
        "step", lambda s: "done" if s["n"] >= 20 else "again",
        {"again": "step", "done": "END"}, max_passes=100,
    )
    return graph.compile()


def timeout_demo():
    print("== 1. a timer stops the run")
    runner = loop_graph("timeout_demo")
    timer = threading.Timer(0.3, runner.stop, args=("timeout after 0.3s",))
    timer.start()
    state = runner.run({"n": 0})              # blocks; the timer fires meanwhile
    timer.cancel()
    print("status  :", runner.status, "| reason:", runner.stop_reason, "| source:", runner.stop_source)
    print("steps   :", state["n"], "of 20")


def hold_demo():
    print("\n== 2. another thread pauses, the main thread resumes")
    runner = loop_graph("hold_demo")
    with ThreadPoolExecutor() as pool:
        future = pool.submit(runner.run, {"n": 0})
        time.sleep(0.2)
        runner.pause("operator hold")
        future.result()                       # run() returns at the pause
    print("status  :", runner.status, "| reason:", runner.pause_reason, "| source:", runner.pause_source)
    print("steps   :", runner.graph_state["n"], "so far")

    paused_id = runner.run_id
    state = runner.resume()
    print("resumed :", runner.status, "| steps:", state["n"], "| same run:", runner.run_id == paused_id)


class PrintEnd(TraceSink):
    def on_run_end(self, trace):
        print("  sink  : run %s… ended %s (source: %s)" % (trace.run_id[:8], trace.status, trace.stop_source))


def review(state: State):
    state["n"] += 1
    pause("needs approval")
    return state


def review_graph():
    graph = OrkesGraph(State, name="review_demo", trace_sinks=[PrintEnd()])
    graph.add_node("review", review)
    graph.add_node("apply", slow_step)
    graph.add_edge(graph.START, "review")
    graph.add_edge("review", "apply")
    graph.add_edge("apply", "END")
    return graph.compile()


def stop_paused_demo():
    print("\n== 3. stop a paused run instead of resuming it")
    runner = review_graph()
    runner.run({"n": 0})
    print("status  :", runner.status, "|", runner.pause_reason)
    runner.stop("rejected")
    print("status  :", runner.status, "| reason:", runner.stop_reason)


def supersede_demo():
    print("\n== 4. run() on a paused runner ends the old run first")
    runner = review_graph()
    runner.run({"n": 0})
    first = runner.run_id
    print("paused  : run %s…" % first[:8])
    runner.run({"n": 100})
    print("now     : run %s… is %s" % (runner.run_id[:8], runner.status))


if __name__ == "__main__":
    timeout_demo()
    hold_demo()
    stop_paused_demo()
    supersede_demo()
