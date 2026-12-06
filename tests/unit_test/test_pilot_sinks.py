"""Trace sinks and the trace file across pauses: on_run_pause / on_run_resume,
on_run_end exactly once, auto_save_trace at the pause, and the visualizer."""
import asyncio
import json
import threading
from typing import List, TypedDict

import pytest

from orkes.exporters import TraceSink
from orkes.graph.core import OrkesGraph
from orkes.pilot import pause, stop
from orkes.shared.schema import to_dict
from orkes.visualizer.generator import TraceInspector


class State(TypedDict):
    log: List[str]


def execute(app, state, mode):
    if mode == "sync":
        return app.run(state)
    return asyncio.run(app.arun(state))


def resume(app, mode):
    if mode == "sync":
        return app.resume()
    return asyncio.run(app.aresume())


def step(name, pause_reason=None, fail=False):
    def node(state):
        state["log"] = state["log"] + [name]
        if pause_reason is not None:
            pause(pause_reason)
        if fail:
            raise ValueError("boom")
        return state
    return node


def linear(sinks=None, pauses=(), fail_at=None, save_to=None):
    """START -> a -> b -> c -> END; nodes in `pauses` pause, `fail_at` raises.
    With `save_to`, the trace is auto-saved into that folder."""
    graph = OrkesGraph(State, trace_sinks=sinks)
    for name in ["a", "b", "c"]:
        graph.add_node(name, step(name, f"at {name}" if name in pauses else None, fail=name == fail_at))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", "c")
    graph.add_edge("c", graph.END)
    app = graph.compile()
    if save_to is not None:
        app.auto_save_trace = True
        app.traces_dir = str(save_to)
    return app


class RecordingSink(TraceSink):
    def __init__(self):
        self.calls = []
        self.threads = {}

    def on_run_start(self, trace):
        self.calls.append("start")

    def on_edge(self, edge_trace):
        self.calls.append(f"edge:{edge_trace.from_node}")

    def on_run_pause(self, trace):
        self.threads["pause"] = threading.get_ident()
        self.calls.append(("pause", trace.status, trace.pause_reason, list(trace.final_state["log"])))

    def on_run_resume(self, trace):
        self.calls.append(("resume", trace.status))

    def on_run_end(self, trace):
        self.threads["end"] = threading.get_ident()
        self.calls.append(("end", trace.status))


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_hooks_arrive_in_order_across_two_pauses(mode):
    sink = RecordingSink()
    app = linear([sink], pauses=("a", "b"))

    execute(app, {"log": []}, mode)
    resume(app, mode)
    resume(app, mode)

    assert sink.calls == [
        "start", "edge:START", "edge:a",
        ("pause", "PAUSED", "at a", ["a"]),
        ("resume", "RUNNING"), "edge:b",
        ("pause", "PAUSED", "at b", ["a", "b"]),
        ("resume", "RUNNING"), "edge:c",
        ("end", "FINISHED"),
    ]


def test_pause_and_end_hooks_run_in_a_worker_thread_under_arun():
    sink = RecordingSink()
    app = linear([sink], pauses=("a",))

    async def main():
        await app.arun({"log": []})
        await app.aresume()
        return threading.get_ident()

    loop_thread = asyncio.run(main())
    assert sink.threads["pause"] != loop_thread
    assert sink.threads["end"] != loop_thread


def test_a_sink_without_the_new_hooks_keeps_working():
    class EndOnly(TraceSink):
        def __init__(self):
            self.ends = []

        def on_run_end(self, trace):
            self.ends.append(trace.status)

    sink = EndOnly()
    app = linear([sink], pauses=("a",))
    app.run({"log": []})
    assert sink.ends == []
    app.resume()
    assert sink.ends == ["FINISHED"]


# --- on_run_end exactly once ------------------------------------------------

def ends(sink):
    return [c for c in sink.calls if isinstance(c, tuple) and c[0] == "end"]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_one_end_when_stopped_while_paused(mode):
    sink = RecordingSink()
    app = linear([sink], pauses=("a",))
    execute(app, {"log": []}, mode)
    app.stop("cancel")
    app.stop("again")
    assert ends(sink) == [("end", "STOPPED")]
    assert sink.calls[-2][0] == "pause"


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_one_end_per_run_when_superseded(mode):
    sink = RecordingSink()
    app = linear([sink], pauses=("a",))
    execute(app, {"log": []}, mode)
    first = app.trace
    execute(app, {"log": []}, mode)

    assert first.status == "STOPPED"
    assert first.stop_source == "superseded"
    # Old run: pause, then end. New run: start and pause, no end yet.
    assert ends(sink) == [("end", "STOPPED")]
    assert [c if isinstance(c, str) else c[0] for c in sink.calls].count("start") == 2


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_one_end_when_the_resumed_run_fails(mode):
    sink = RecordingSink()
    app = linear([sink], pauses=("a",), fail_at="b")
    execute(app, {"log": []}, mode)
    with pytest.raises(ValueError):
        resume(app, mode)
    assert ends(sink) == [("end", "FAILED")]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_one_end_when_stopped_from_a_node_after_a_resume(mode):
    sink = RecordingSink()
    graph = OrkesGraph(State, trace_sinks=[sink])
    graph.add_node("a", step("a", "wait"))

    def b(state):
        stop("enough")
        return state

    graph.add_node("b", b)
    graph.add_node("c", step("c"))
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", "c")
    graph.add_edge("c", graph.END)
    app = graph.compile()

    execute(app, {"log": []}, mode)
    resume(app, mode)
    assert ends(sink) == [("end", "STOPPED")]


# --- Acting on the notification ---------------------------------------------

class ActOnPause(TraceSink):
    """Hands each pause to another thread, which resumes or stops the run."""

    def __init__(self, action):
        self.action = action
        self.runner = None
        self.calls = []
        self.worker = None
        self.done = threading.Event()

    def on_run_pause(self, trace):
        self.calls.append("pause")
        self.worker = threading.Thread(target=self._act)
        self.worker.start()

    def _act(self):
        try:
            if self.action == "resume":
                self.runner.resume()
            else:
                self.runner.stop("from sink")
        finally:
            self.done.set()

    def on_run_resume(self, trace):
        self.calls.append("resume")

    def on_run_end(self, trace):
        self.calls.append(("end", trace.status))


@pytest.mark.parametrize("action,status", [("resume", "FINISHED"), ("stop", "STOPPED")])
def test_another_thread_acts_as_soon_as_on_run_pause_fires(action, status):
    sink = ActOnPause(action)
    app = linear([sink], pauses=("a",))
    sink.runner = app

    app.run({"log": []})
    assert sink.done.wait(5)
    sink.worker.join(5)

    assert app.status == status
    expected = ["pause", "resume", ("end", status)] if action == "resume" else ["pause", ("end", status)]
    assert sink.calls == expected


def test_a_sink_may_stop_the_run_from_inside_on_run_pause():
    class StopInside(RecordingSink):
        runner = None

        def on_run_pause(self, trace):
            super().on_run_pause(trace)
            self.runner.stop("no")

    sink = StopInside()
    app = linear([sink], pauses=("a",))
    sink.runner = app
    app.run({"log": []})            # would deadlock if the stop waited on itself

    assert app.status == "STOPPED"
    assert app.stop_reason == "no"
    assert ends(sink) == [("end", "STOPPED")]


def test_a_sink_may_stop_the_run_from_inside_on_run_pause_under_arun():
    class StopInside(RecordingSink):
        runner = None

        def on_run_pause(self, trace):
            super().on_run_pause(trace)
            self.runner.stop("no")

    sink = StopInside()
    app = linear([sink], pauses=("a",))
    sink.runner = app
    asyncio.run(app.arun({"log": []}))

    assert app.status == "STOPPED"
    assert ends(sink) == [("end", "STOPPED")]


def test_a_failing_pause_hook_does_not_break_the_run():
    class Broken(TraceSink):
        def on_run_pause(self, trace):
            raise RuntimeError("sink down")

        def on_run_resume(self, trace):
            raise RuntimeError("sink down")

    app = linear([Broken()], pauses=("a",))
    app.run({"log": []})
    assert app.status == "PAUSED"
    assert app.resume()["log"] == ["a", "b", "c"]
    assert app.status == "FINISHED"


# --- Trace file -------------------------------------------------------------

def read_trace(app, tmp_path):
    with open(tmp_path / f"trace_{app.run_id}.json", encoding="utf-8") as f:
        return json.load(f)


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_auto_save_writes_the_trace_at_the_pause(mode, tmp_path):
    app = linear(pauses=("a",), save_to=tmp_path)
    execute(app, {"log": []}, mode)

    saved = read_trace(app, tmp_path)
    assert saved["status"] == "PAUSED"
    assert saved["pause_reason"] == "at a"
    assert saved["final_state"] == {"log": ["a"]}
    assert len(saved["pauses"]) == 1 and saved["pauses"][0]["resumed_at"] is None

    resume(app, mode)
    saved = read_trace(app, tmp_path)
    assert saved["status"] == "FINISHED"
    assert saved["final_state"] == {"log": ["a", "b", "c"]}
    assert saved["pauses"][0]["resumed_at"] is not None
    assert len(list(tmp_path.glob("trace_*.json"))) == 1


def test_auto_save_rewrites_the_file_on_resume(tmp_path):
    seen = []

    graph = OrkesGraph(State)
    graph.add_node("a", step("a", "wait"))

    def b(state):
        seen.append(read_trace(app, tmp_path)["status"])
        return state

    graph.add_node("b", b)
    graph.add_edge(graph.START, "a")
    graph.add_edge("a", "b")
    graph.add_edge("b", graph.END)
    app = graph.compile()
    app.auto_save_trace = True
    app.traces_dir = str(tmp_path)

    app.run({"log": []})
    app.resume()
    assert seen == ["RUNNING"]


def test_auto_save_writes_a_run_stopped_while_paused(tmp_path):
    app = linear(pauses=("a",), save_to=tmp_path)
    app.run({"log": []})
    app.stop("drop it")

    saved = read_trace(app, tmp_path)
    assert saved["status"] == "STOPPED"
    assert saved["stop_reason"] == "drop it"
    assert saved["stop_source"] == "external"


# --- Visualizer -------------------------------------------------------------

def test_visualizer_shows_a_paused_run():
    app = linear(pauses=("a",))
    app.run({"log": []})
    page = TraceInspector().generate_html(to_dict(app.trace))
    assert "PAUSED" in page
    assert "Paused By" in page
    assert "node:a" in page


def test_visualizer_shows_a_paused_then_stopped_run():
    app = linear(pauses=("a",))
    app.run({"log": []})
    app.stop({"why": "budget"})
    page = TraceInspector().generate_html(to_dict(app.trace))
    assert "STOPPED" in page
    assert "Stopped By" in page
    assert "external" in page and "budget" in page
    assert "Pauses" in page
    assert "Paused By" not in page
