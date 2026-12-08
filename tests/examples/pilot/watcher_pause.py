"""Paused and stopped runs in Orkes Watcher.

Needs a running Watcher and a project ingest key:

    WATCHER_URL=http://localhost:8000 WATCHER_API_KEY=<key> python watcher_pause.py

1. A run pauses in a node. While it waits, the dashboard shows the run as
   still going, with its edges up to the pause. Press Enter (or pass --auto
   to wait 5 seconds); the script edits the state and resumes, and the same
   run continues and ends once, as finished.
2. A node stops the run on a budget. The dashboard shows it as finished;
   its run_end carries stop_reason and stop_source. (Watcher 1.0 doesn't
   store those two fields yet, so they show up in this script's output only.)

A pause longer than the project's abandon_after_minutes (30 by default) gets
the run marked failed by the watcher; the sink then logs one warning and
sends nothing more for it.
"""
import logging
import os
import sys
import time
from typing import List, TypedDict

from orkes.exporters.watcher import WatcherSink
from orkes.graph.core import OrkesGraph
from orkes.pilot import pause, stop


class State(TypedDict):
    log: List[str]
    spent: int


def plan(state: State):
    state["log"].append("plan")
    state["spent"] += 3
    return state


def draft(state: State):
    state["log"].append("draft")
    state["spent"] += 4
    pause("review the draft before publishing")
    return state


def expensive(state: State):
    state["log"].append("expensive")
    state["spent"] += 50
    if state["spent"] > 20:
        stop(f"over budget: spent {state['spent']} of 20")
    return state


def publish(state: State):
    state["log"].append("publish")
    return state


def graph(sink, name, middle):
    g = OrkesGraph(State, name=name, trace_sinks=[sink])
    g.add_node("plan", plan)
    g.add_node(middle.__name__, middle)
    g.add_node("publish", publish)
    g.add_edge(g.START, "plan")
    g.add_edge("plan", middle.__name__)
    g.add_edge(middle.__name__, "publish")
    g.add_edge("publish", g.END)
    return g.compile()


def paused_run(sink, auto):
    print("== 1. A run that pauses")
    runner = graph(sink, "watcher_pause_demo", draft)
    runner.run({"log": [], "spent": 0})
    print(f"run_id : {runner.run_id}")
    print(f"status : {runner.status} ({runner.pause_reason})")
    print("Watcher: the run is still going and shows 3 edges; the last, draft->publish, is where draft paused.")
    if auto:
        time.sleep(5)
    else:
        input("Press Enter to resume... ")
    runner.graph_state["log"].append("approved by reviewer")
    runner.resume()
    print(f"status : {runner.status}, log {runner.graph_state['log']}")
    print(f"paused : {runner.trace.paused_time:.1f}s of {runner.trace.elapsed_time:.1f}s")
    print("Watcher: the same run, now finished, with 4 edges.\n")


def stopped_run(sink):
    print("== 2. A run that stops itself")
    runner = graph(sink, "watcher_stop_demo", expensive)
    runner.run({"log": [], "spent": 0})
    print(f"run_id : {runner.run_id}")
    print(f"status : {runner.status}")
    print(f"sent   : status FINISHED, stop_reason {runner.stop_reason!r}, stop_source {runner.stop_source!r}")
    print("Watcher: finished, with 3 edges; the last, expensive->publish, is where expensive stopped. publish never ran.")


if __name__ == "__main__":
    url, key = os.environ.get("WATCHER_URL"), os.environ.get("WATCHER_API_KEY")
    if not (url and key):
        sys.exit("Set WATCHER_URL and WATCHER_API_KEY (a project ingest key) first.")
    logging.basicConfig(level=logging.WARNING)
    sink = WatcherSink(api_key=key, base_url=url)
    paused_run(sink, auto="--auto" in sys.argv)
    stopped_run(sink)
