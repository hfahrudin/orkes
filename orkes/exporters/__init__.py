"""Trace sinks: objects that receive a graph's trace while it runs.

Attach them with `OrkesGraph(..., trace_sinks=[...])`. orkes calls each method
at a fixed point of every run; a sink that raises is logged and skipped, so it
can never break the run. Subclass `TraceSink` and override only what you need.

`WatcherSink` (in `orkes.exporters.watcher`) sends traces to Orkes Watcher.
"""
from orkes.graph.schema import EdgeTrace, TracesSchema


class TraceSink:
    """Receives a run's trace as it happens. Every method is optional.

    Methods are called from the thread running the graph and should return
    quickly (queue the data and send it elsewhere). Under `arun()` and
    `aresume()`, `on_run_pause` and `on_run_end` run in a worker thread, so
    they may wait briefly to flush.
    The current run's trace is also available as `orkes.shared.context.trace_var`.

    A run that pauses is still one run: `on_run_start` once, then edges,
    `on_run_pause` / `on_run_resume` for each pause, and `on_run_end` once
    when it finishes, fails or stops. A sink that implements only
    `on_run_end` sees a paused run only when it ends.
    """

    def on_run_start(self, trace: TracesSchema) -> None:
        """A run started. `trace` has its run_id, graph name and node list,
        status "RUNNING", and no edges yet."""

    def on_edge(self, edge_trace: EdgeTrace) -> None:
        """An edge traversal finished (successfully or not) and was added to
        the trace. Parallel branch edges arrive before their parent edge."""

    def on_run_pause(self, trace: TracesSchema) -> None:
        """The run paused. `trace.status == "PAUSED"`; `pause_reason` and
        `pause_source` are set; `final_state` is the state so far. More
        edges may follow if it's resumed.

        Called after `run()`/`resume()` has handed control back, so a sink
        may call `runner.resume()` or `runner.stop()` from another thread
        as soon as it's notified."""

    def on_run_resume(self, trace: TracesSchema) -> None:
        """A paused run continues. `trace.status == "RUNNING"` again."""

    def on_run_end(self, trace: TracesSchema) -> None:
        """The run finished, failed or stopped. Called once per run, never
        for a pause. `trace` has its final status, elapsed_time, error,
        failed_node, stop_reason/stop_source and final_state."""


__all__ = ["TraceSink"]
