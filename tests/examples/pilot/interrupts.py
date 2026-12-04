"""Ctrl+C and task.cancel() end a run as STOPPED, not FAILED.

Unlike stop() and pause(), these cut into the node that's running: its work
is lost, and the state is what it was before that node. The interrupt is
still raised to the caller, as Python expects; the trace just records it as
a stop instead of a crash.

1. Ctrl+C during run(). Press Ctrl+C while it runs, or pass --auto to have
   the script send the signal itself after a second.
2. task.cancel() on an arun() task.

Each run's trace is saved under traces/.
"""
import asyncio
import os
import signal
import sys
import threading
import time
from typing import TypedDict

from orkes.graph.core import OrkesGraph


class State(TypedDict):
    n: int


def slow_step(state: State):
    time.sleep(0.2)
    state["n"] += 1
    print("  step", state["n"])
    return state


async def aslow_step(state: State):
    await asyncio.sleep(0.2)
    state["n"] += 1
    print("  step", state["n"])
    return state


def loop_graph(name, node):
    graph = OrkesGraph(State, name=name)
    graph.add_node("step", node)
    graph.add_edge(graph.START, "step")
    graph.add_conditional_edge(
        "step", lambda s: "done" if s["n"] >= 50 else "again",
        {"again": "step", "done": "END"}, max_passes=100,
    )
    return graph.compile()


def show(runner):
    runner.save_run_trace()
    print("status      :", runner.status, "| source:", runner.stop_source)
    print("trace       : status=%s error=%s failed_node=%s"
          % (runner.trace.status, runner.trace.error, runner.trace.failed_node))
    print("state       : n =", runner.graph_state["n"])
    print("saved to    : traces/trace_%s.json" % runner.run_id)


def ctrl_c_demo(auto):
    print("== 1. Ctrl+C during run()" + (" (sending it in 1s)" if auto else " -- press Ctrl+C"))
    runner = loop_graph("ctrl_c_demo", slow_step)
    if auto:
        threading.Timer(1.0, os.kill, args=(os.getpid(), signal.SIGINT)).start()
    try:
        runner.run({"n": 0})
    except KeyboardInterrupt:
        print("caught      : KeyboardInterrupt (re-raised by run())")
    show(runner)


def cancel_demo():
    print("\n== 2. task.cancel() on arun()")
    runner = loop_graph("cancel_demo", aslow_step)

    async def main():
        task = asyncio.create_task(runner.arun({"n": 0}))
        await asyncio.sleep(0.7)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            print("caught      : CancelledError (re-raised by arun())")

    asyncio.run(main())
    show(runner)


if __name__ == "__main__":
    ctrl_c_demo(auto="--auto" in sys.argv)
    cancel_demo()
