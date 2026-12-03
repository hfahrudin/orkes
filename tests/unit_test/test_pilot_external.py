"""runner.pause() / runner.stop() from outside the run: other threads, tasks, a paused run."""
import asyncio
import threading
import time
from typing import List, TypedDict

import pytest

from orkes.exporters import TraceSink
from orkes.graph.core import OrkesGraph
from orkes.pilot import pause


class State(TypedDict):
    log: List[str]


class RecordingSink(TraceSink):
    def __init__(self):
        self.ends = []

    def on_run_end(self, trace):
        self.ends.append((trace.run_id, trace.status, trace.stop_source))


def step(name):
    def node(state):
        state["log"] = state["log"] + [name]
        return state
    return node


def gated(traced=True, sinks=None):
    """START -> a -> b -> c -> END, where `a` waits until the test lets it go.

    Returns the runner and two events: `started` is set when `a` is running,
    `go` lets `a` finish. This makes "call stop() while a node runs"
    deterministic.
    """
    started, go = threading.Event(), threading.Event()

    def a(state):
        started.set()
        assert go.wait(5)
        state["log"] = state["log"] + ["a"]
        return state

    graph = OrkesGraph(State, traced=traced, trace_sinks=sinks)
    graph.add_node("a", a)
    graph.add_node("b", step("b"))
    graph.add_node("c", step("c"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", "c")
    graph.add_edge("c", graph.END)
    return graph.compile(), started, go


def run_in_thread(runner, state):
    out = {}

    def target():
        out["state"] = runner.run(state)

    t = threading.Thread(target=target)
    t.start()
    return t, out


@pytest.mark.parametrize("traced", [True, False])
def test_stop_from_another_thread(traced):
    runner, started, go = gated(traced)
    t, out = run_in_thread(runner, {"log": []})
    assert started.wait(5)
    runner.stop("timeout")
    go.set()
    t.join(5)

    assert out["state"]["log"] == ["a"]
    assert runner.status == "STOPPED"
    assert runner.stop_reason == "timeout"
    assert runner.stop_source == "external"
    if traced:
        assert runner.trace.status == "STOPPED"
        assert runner.trace.stop_source == "external"


@pytest.mark.parametrize("traced", [True, False])
def test_pause_from_another_thread_then_resume(traced):
    runner, started, go = gated(traced)
    t, out = run_in_thread(runner, {"log": []})
    assert started.wait(5)
    runner.pause("operator hold")
    go.set()
    t.join(5)

    assert out["state"]["log"] == ["a"]
    assert runner.status == "PAUSED"
    assert runner.pause_source == "external"

    result = runner.resume()
    assert result["log"] == ["a", "b", "c"]
    assert runner.status == "FINISHED"


def paused_runner(traced=True, sinks=None):
    graph = OrkesGraph(State, traced=traced, trace_sinks=sinks)

    def a(state):
        state["log"] = state["log"] + ["a"]
        pause("review")
        return state

    graph.add_node("a", a)
    graph.add_node("b", step("b"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    runner = graph.compile()
    runner.run({"log": []})
    assert runner.status == "PAUSED"
    return runner


@pytest.mark.parametrize("traced", [True, False])
def test_stop_on_a_paused_run_ends_it_now(traced):
    sink = RecordingSink()
    runner = paused_runner(traced, sinks=[sink] if traced else None)
    runner.stop("rejected in review")

    assert runner.status == "STOPPED"
    assert runner.stop_reason == "rejected in review"
    assert runner.stop_source == "external"
    assert runner.pause_reason == "review"
    if traced:
        assert runner.trace.status == "STOPPED"
        assert runner.trace.final_state["log"] == ["a"]
        assert runner.trace.paused_time >= 0
        assert runner.trace.pauses[0]["resumed_at"] is None
        assert sink.ends == [(runner.run_id, "STOPPED", "external")]
    with pytest.raises(RuntimeError, match="needs a paused run"):
        runner.resume()


def test_run_while_paused_supersedes_the_old_run():
    sink = RecordingSink()
    runner = paused_runner(sinks=[sink])
    old_id = runner.run_id

    runner.run({"log": []})                    # pauses again, as a new run
    assert runner.run_id != old_id
    assert sink.ends == [(old_id, "STOPPED", "superseded")]
    assert runner.status == "PAUSED"


def test_arun_while_paused_supersedes_the_old_run():
    sink = RecordingSink()
    runner = paused_runner(sinks=[sink])
    old_id = runner.run_id

    asyncio.run(runner.arun({"log": []}))
    assert runner.run_id != old_id
    assert sink.ends == [(old_id, "STOPPED", "superseded")]


@pytest.mark.parametrize("traced", [True, False])
def test_calls_with_nothing_to_act_on_do_nothing(traced):
    graph = OrkesGraph(State, traced=traced)
    graph.add_node("a", step("a"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", graph.END)
    runner = graph.compile()

    runner.pause("too early")
    runner.stop("too early")
    assert runner.status == "IDLE"

    runner.run({"log": []})
    runner.pause("too late")
    runner.stop("too late")
    assert runner.status == "FINISHED"
    assert runner.stop_reason is None and runner.pause_reason is None
    if traced:
        assert runner.trace.status == "FINISHED"
        assert runner.trace.pauses == []


def test_runner_method_from_inside_a_node_records_the_node():
    graph = OrkesGraph(State)
    holder = {}

    def a(state):
        holder["runner"].stop("from the node")
        return state

    graph.add_node("a", a)
    graph.add_node("b", step("b"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    runner = holder["runner"] = graph.compile()
    runner.run({"log": []})
    assert runner.stop_source == "node:a"


def test_stopping_another_runner_from_a_node_is_external():
    other, started, go = gated()
    t, _ = run_in_thread(other, {"log": []})
    assert started.wait(5)

    graph = OrkesGraph(State)

    def a(state):
        other.stop("stopped by a sibling run")
        return state

    graph.add_node("a", a)
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", graph.END)
    graph.compile().run({"log": []})
    go.set()
    t.join(5)
    assert other.status == "STOPPED"
    assert other.stop_source == "external"


def test_resume_and_stop_racing_end_the_run_once():
    outcomes = set()
    for i in range(60):
        sink = RecordingSink()
        runner = paused_runner(sinks=[sink])
        barrier = threading.Barrier(2)
        errors = []
        # Vary which side gets in first.
        delay_resume, delay_stop = [(0, 0), (0.002, 0), (0, 0.002)][i % 3]

        def do_resume():
            barrier.wait()
            time.sleep(delay_resume)
            try:
                runner.resume()
            except RuntimeError as e:
                errors.append(e)

        def do_stop():
            barrier.wait()
            time.sleep(delay_stop)
            runner.stop("race")

        threads = [threading.Thread(target=do_resume), threading.Thread(target=do_stop)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)

        # Stop won: resume raised, the run is STOPPED. Resume won: the stop
        # either became a request (STOPPED at the next boundary) or came after
        # the end and did nothing (FINISHED). Always exactly one end.
        assert len(sink.ends) == 1
        if errors:
            assert runner.status == "STOPPED"
            outcomes.add("stop won")
        else:
            assert runner.status in ("STOPPED", "FINISHED")
            outcomes.add("resume won")
    assert outcomes == {"stop won", "resume won"}


def test_stop_from_another_task_while_awaiting():
    async def main():
        go = asyncio.Event()

        async def a(state):
            await go.wait()
            state["log"] = state["log"] + ["a"]
            return state

        graph = OrkesGraph(State)
        graph.add_node("a", a)
        graph.add_node("b", step("b"))
        graph.add_edge(graph.START, "a")
        graph.add_edge("a", "b")
        graph.add_edge("b", graph.END)
        runner = graph.compile()

        task = asyncio.create_task(runner.arun({"log": []}))
        await asyncio.sleep(0.01)
        runner.stop("cancelled by user")
        go.set()
        result = await task
        return runner, result

    runner, result = asyncio.run(main())
    assert result["log"] == ["a"]
    assert runner.status == "STOPPED"
    assert runner.stop_source == "external"


def test_timer_stops_a_long_loop():
    graph = OrkesGraph(State)
    graph.add_node("tick", lambda s: (threading.Event().wait(0.01), s)[1])
    graph.add_edge(graph.START, "tick")
    graph.add_conditional_edge("tick", lambda s: "again", {"again": "tick", "done": "END"},
                               max_passes=10_000)
    runner = graph.compile()

    timer = threading.Timer(0.1, runner.stop, args=("timeout",))
    timer.start()
    runner.run({"log": []})
    timer.cancel()
    assert runner.status == "STOPPED"
    assert runner.stop_reason == "timeout"
