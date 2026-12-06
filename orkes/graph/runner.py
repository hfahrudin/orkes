import copy
import dataclasses
import logging
import threading
import time
import uuid
import os
from collections.abc import Mapping
from typing import Dict, Union, Optional
from orkes.graph.unit import ForwardEdge, ConditionalEdge
from orkes.graph.schema import NodePoolItem, TracesSchema
from orkes.shared.schema import to_dict, to_json
from orkes.graph.unit import _EndNode, _StartNode, AggregationNode
from orkes.visualizer.generator import TraceInspector
from orkes.shared.context import trace_var, edge_id_var, edge_trace_var, run_var
from orkes.graph.trace_state import DEFAULT_TRACE_LIMIT, diff_state, _Limiter, _MessageLog

logger = logging.getLogger("orkes")

# Cap on a run's `error` text (message plus traceback), in bytes.
MAX_ERROR_BYTES = 8 * 1024


class _RunStopped(Exception):
    """Raised at a node boundary to unwind a stopped run. Only runner frames
    sit between where it's raised and where it's caught, so user code never
    sees it."""


def _snapshot(state: Dict) -> Dict:
    """Copies state for a trace snapshot, deep so later in-place changes by
    other nodes don't alter it. Falls back to a shallow copy for state that
    can't be deep-copied (e.g. holds a lock or client object)."""
    try:
        return copy.deepcopy(state)
    except Exception:
        return dict(state)


def _describe_edge(edge) -> str:
    """A readable name for an edge, e.g. "conditional edge from 'loop'"."""
    kind = (edge.edge_type or "").strip("_")
    from_name = edge.from_node.node.name
    if edge.to_node is not None:
        return f"{kind} edge '{from_name}' -> '{edge.to_node.node.name}'"
    return f"{kind} edge from '{from_name}'"


def _format_error(error: BaseException) -> str:
    """The exception as "ExceptionType: message"."""
    return f"{type(error).__name__}: {error}"


def _format_error_with_traceback(error: BaseException) -> str:
    """"ExceptionType: message", a newline, then the traceback. Capped at
    MAX_ERROR_BYTES by cutting the oldest frames, so the line that raised stays."""
    import traceback  # imported here: only needed when a run fails

    header = _format_error(error)
    tb = "Traceback (most recent call last):\n" + "".join(traceback.format_tb(error.__traceback__))
    text = f"{header}\n{tb}"
    if len(text.encode()) <= MAX_ERROR_BYTES:
        return text
    prefix = f"{header}\n...\n"
    budget = MAX_ERROR_BYTES - len(prefix.encode())
    if budget <= 0:
        return header.encode()[:MAX_ERROR_BYTES].decode(errors="ignore")
    return prefix + tb.encode()[-budget:].decode(errors="ignore")


def _check_node_result(node, result) -> Dict:
    """Ensures a node returned a dict of state, with a clear error if not."""
    if not isinstance(result, Mapping):
        raise TypeError(
            f"Node '{node.name}' must return the state dict (or a dict of updates), "
            f"got {type(result).__name__}."
        )
    return result

class GraphRunner:
    """Executes a compiled OrkesGraph, managing state and tracing the execution.

    The GraphRunner takes a compiled graph and an initial state, then traverses the
    graph, executing the nodes and updating the state accordingly. It also records
    traces of the execution, which can be saved to a file and visualized.

    Attributes:
        state_def (type): The TypedDict class that defines the shared state of the graph.
        nodes_pool (Dict[str, NodePoolItem]): A dictionary of all nodes in the graph.
        graph_state (Dict): The current state of the graph.
        run_id (str): A unique identifier for the current run.
        graph_name (str): The name of the graph being executed.
        graph_description (str): The description of the graph being executed.
        trace (TracesSchema): The trace of the current run.
        traces_dir (str): The directory where traces are saved.
        run_number (int): The current step number in the execution.
        auto_save_trace (bool): If True, the trace is automatically saved after execution.
        trace_inspector (TraceInspector): An object to generate a visualization of the trace.
    """

    def __init__(self, graph_name: str, graph_description: str, nodes_pool: Dict[str, NodePoolItem], graph_type: Dict, traces_dir: str = "traces", auto_save_trace: bool = False, traced: bool = True, trace_sinks: Optional[list] = None, trace_limit: Optional[int] = DEFAULT_TRACE_LIMIT):
        """Initializes the GraphRunner.

        Args:
            graph_name (str): The name of the graph.
            graph_description (str): The description of the graph.
            nodes_pool (Dict[str, NodePoolItem]): The dictionary of nodes in the graph.
            graph_type (Dict): The TypedDict class that defines the shared state.
            traces_dir (str, optional): The directory to save traces. Defaults to "traces".
            auto_save_trace (bool, optional): Whether to automatically save traces.
                                            Defaults to False.
            traced (bool, optional): Whether to enable tracing. Defaults to True.
            trace_sinks (list, optional): Objects that receive the trace as the
                run happens (see `orkes.exporters.TraceSink`).
            trace_limit (int, optional): Largest size, in bytes, of one recorded
                value; see `OrkesGraph`. `None` records everything.
        """
        self.state_def = graph_type
        self.nodes_pool = nodes_pool
        self.graph_state: Dict = {}
        self.run_id = str(uuid.uuid4())
        self.graph_name = graph_name
        self.graph_description = graph_description
        self.traced = traced
        self.trace = None
        self.trace_inspector = None
        if self.traced:
            self.trace = self._new_trace()
            self.trace_inspector = TraceInspector()

        self.traces_dir = traces_dir
        self.run_number = 0
        self.auto_save_trace = auto_save_trace
        self.trace_limit = trace_limit
        self._limiter = _Limiter(None)
        self._pending_branch_results = None
        # Per-run pass count for each edge, keyed by edge id. Kept on the
        # runner (not on the shared Edge objects) so separate compile()'d
        # runners and sequential runs never share counters.
        self._edge_passes: Dict[str, int] = {}
        self._failed_node: Optional[str] = None
        # Private copy of the state as the trace records it so far; each
        # edge's `state_update` is the difference from it.
        self._reference: Optional[Dict] = None
        # Numbers the run's LLM calls and records what each was sent.
        self._llm_log: Optional[_MessageLog] = None
        # Entry nodes of the parallel branches being run, outermost first.
        self._branch_path: list = []
        self.trace_sinks = list(trace_sinks or [])
        # Run control (orkes.pilot). `status` is IDLE until the first run.
        self.status = "IDLE"
        self.stop_reason = None
        self.stop_source: Optional[str] = None
        self.pause_reason = None
        self.pause_source: Optional[str] = None
        self._stop_request = None
        self._pause_request = None
        # The trace's `pauses` entry for the pending or current pause.
        self._pause_entry: Optional[Dict] = None
        # Name of the node a paused run continues from.
        self._cursor: Optional[str] = None
        self._paused_at: Optional[float] = None
        # Guards status changes, which runner.pause()/stop()/resume() can make
        # from other threads while a run is in progress or paused.
        self._lock = threading.Lock()
        # "node:<name>" / "gate:<name>" of what is running now, so a request
        # can record where it came from.
        self._active_source: Optional[str] = None
        self._running = False
        # Cleared when a traced run pauses, set once the sinks have had
        # `on_run_pause`. A resume or stop from another thread waits for it,
        # so sinks always see the pause before what follows it.
        self._pause_delivered = threading.Event()
        self._pause_delivered.set()
        self._delivering_thread: Optional[int] = None
        self.has_async_components = self._compute_has_async_components(nodes_pool)

    def _new_trace(self) -> TracesSchema:
        """Builds an empty trace for the current `run_id`."""
        return TracesSchema(
            run_id=self.run_id,
            graph_name=self.graph_name,
            graph_description=self.graph_description,
            nodes_trace=[v.node.node_trace for v in self.nodes_pool.values()],
            edges_trace=[]
        )

    def _start_run(self, invoke_state: Dict) -> None:
        """Validates the input and resets all per-run state, so every call to
        `run()`/`arun()` is a separate run with its own id, trace and counters."""
        unknown_keys = [key for key in invoke_state if key not in self.state_def.__annotations__]
        if unknown_keys:
            raise KeyError(f"The following keys are not defined in the graph state: {unknown_keys}")

        self.run_id = str(uuid.uuid4())
        self.run_number = 0
        self._edge_passes = {}
        self._pending_branch_results = None
        self._failed_node = None
        self.status = "RUNNING"
        self.stop_reason = None
        self.stop_source = None
        self.pause_reason = None
        self.pause_source = None
        self._stop_request = None
        self._pause_request = None
        self._pause_entry = None
        self._cursor = None
        self._paused_at = None
        self._active_source = None
        # Copy so the caller's dict isn't modified in place.
        self.graph_state = dict(invoke_state)
        self._branch_path = []
        self._reference = None
        self._llm_log = None
        if self.traced:
            self._llm_log = _MessageLog()
            self._limiter = _Limiter(self.trace_limit)
            self.trace = self._new_trace()
            self.trace.start_time = time.time()
            self._reference = _snapshot(self.graph_state)
            # Shares values with the reference, which replaces values and
            # never changes them in place.
            self.trace.initial_state = self._limiter.state(dict(self._reference), "the initial")

    def _end_run(self, status: str, error: Optional[BaseException] = None) -> None:
        """Records the final status, state, error and elapsed time of a traced run."""
        self.trace.final_state = self._limiter.state(_snapshot(self.graph_state), "the final")
        self.trace.status = status
        if status == "FAILED":
            self.trace.error = _format_error_with_traceback(error)
            self.trace.failed_node = self._failed_node
        elif status == "STOPPED":
            self.trace.stop_reason = self.stop_reason
            self.trace.stop_source = self.stop_source
        self.trace.elapsed_time = time.time() - self.trace.start_time
        if self.auto_save_trace:
            self.save_run_trace()

    def pause(self, reason=None) -> None:
        """Asks the run to pause before its next node.

        Safe to call from any thread, and from a node or gate (where
        `orkes.pilot.pause()` is the shortcut). Returns at once; the run
        pauses when the node that's running now finishes, and `run()` returns
        with `status == "PAUSED"`. Inside a parallel branch, the pause waits
        for every branch and lands before the aggregation node.

        Does nothing unless the run is in progress (`status == "RUNNING"`):
        a pause can race the run's natural end.

        Args:
            reason: Why, stored as `pause_reason` and in the trace. Any
                JSON-serialisable value.
        """
        source = self._caller_source()
        with self._lock:
            self._request_pause(reason, source)

    def stop(self, reason=None) -> None:
        """Ends the run as "STOPPED".

        Safe to call from any thread, and from a node or gate (where
        `orkes.pilot.stop()` is the shortcut). While the run is in progress,
        it returns at once and the run ends when the node that's running now
        finishes. On a paused run, the run ends right away. Otherwise it
        does nothing.

        Args:
            reason: Why, stored as `stop_reason` and in the trace. Any
                JSON-serialisable value.
        """
        source = self._caller_source()
        with self._lock:
            if self.status != "PAUSED":
                self._request_stop(reason, source)
                return
            self._claim_paused_for_stop(reason, source)
        self._end_stopped_pause()

    def _caller_source(self) -> str:
        """"node:<name>"/"gate:<name>" when called from inside this runner's
        run, otherwise "external"."""
        if run_var.get() is self and self._active_source is not None:
            return self._active_source
        return "external"

    def _claim_paused_for_stop(self, reason, source: str) -> None:
        """Marks a paused run as stopped. Caller holds `_lock` and has checked
        `status == "PAUSED"`; `_end_stopped_pause()` must follow, outside it."""
        self.status = "STOPPED"
        self.stop_reason, self.stop_source = reason, source
        self._cursor = None
        self._record_pause_edit()
        self._pause_entry = None
        if self.traced:
            self.trace.paused_time += time.time() - self._paused_at
        self._paused_at = None

    def _end_stopped_pause(self) -> None:
        """Records the end of a run stopped while paused and tells the sinks."""
        if self.traced:
            self._wait_pause_delivered()
            self._end_run("STOPPED")
            self._notify_sinks("on_run_end", self.trace)

    def _supersede_pause(self) -> bool:
        """Ends a paused run as STOPPED ("superseded") before a new run starts.
        Returns whether there was one; the caller then calls `_end_stopped_pause()`."""
        with self._lock:
            if self.status != "PAUSED":
                return False
            self._claim_paused_for_stop(None, "superseded")
        return True

    def _request_stop(self, reason, source: Optional[str]) -> None:
        """Asks the run to stop at the next node boundary. The first request
        wins; does nothing unless the run is in progress. Caller holds `_lock`."""
        if self.status != "RUNNING" or self._stop_request is not None:
            return
        self._stop_request = (reason, source)
        self.stop_reason, self.stop_source = reason, source
        # A stop overrules a pending pause.
        if self._pause_request is not None:
            self._pause_request = None
            self._ignore_pause_entry()

    def _request_pause(self, reason, source: Optional[str]) -> None:
        """Asks the run to pause at the next top-level node boundary. The
        first request wins; later ones are recorded as ignored. Does nothing
        unless the run is in progress, or when a stop is already requested.
        Caller holds `_lock`."""
        if self.status != "RUNNING" or self._stop_request is not None:
            return
        entry = {"at": time.time(), "reason": reason, "source": source,
                 "resumed_at": None, "ignored": False}
        if self._pause_request is not None:
            entry["ignored"] = True
            if self.traced:
                self.trace.pauses.append(entry)
            return
        self._pause_request = (reason, source)
        if self.traced:
            self.trace.pauses.append(entry)
            self._pause_entry = entry

    def _ignore_pause_entry(self) -> None:
        """Marks the pending pause's trace entry as one that never took effect."""
        if self._pause_entry is not None:
            self._pause_entry["ignored"] = True
            self._pause_entry = None

    def _status_after_traversal(self) -> str:
        """How a traversal that returned (didn't raise) left the run."""
        if self._stop_request is not None:
            # A stop requested by the last node before END has no boundary
            # left to take effect at; it still ends the run as STOPPED.
            return "STOPPED"
        if self._cursor is not None:
            return "PAUSED"
        if self._pause_request is not None:
            # Requested by the last node before END: nothing is left to resume.
            self._pause_request = None
            self._ignore_pause_entry()
        return "FINISHED"

    def _traverse_to_status(self, start_edge) -> str:
        """Traverses from `start_edge` and returns how the run ended:
        "FINISHED", "STOPPED" or "PAUSED". Errors propagate."""
        try:
            self.traverse_graph(start_edge, self.graph_state.copy())
        except _RunStopped:
            return "STOPPED"
        return self._status_after_traversal()

    async def _atraverse_to_status(self, start_edge) -> str:
        """Async counterpart to `_traverse_to_status`."""
        try:
            await self.atraverse_graph(start_edge, self.graph_state.copy())
        except _RunStopped:
            return "STOPPED"
        return self._status_after_traversal()

    def _pause_run(self) -> None:
        """Records a pause that took effect. The run isn't over: no
        `on_run_end`, and `resume()` continues from `self._cursor`."""
        reason, source = self._pause_request
        self._pause_request = None
        self.pause_reason, self.pause_source = reason, source
        self._paused_at = time.time()
        if self.traced:
            trace = self.trace
            trace.status = "PAUSED"
            trace.pause_reason, trace.pause_source = reason, source
            trace.final_state = self._limiter.state(_snapshot(self.graph_state), "the final")
            trace.elapsed_time = self._paused_at - trace.start_time
            if self._pause_entry is not None:
                self._pause_entry["at"] = self._paused_at
                self._pause_entry["after_edge"] = self.run_number
            self._pause_delivered.clear()
            if self.auto_save_trace:
                self.save_run_trace()

    def _deliver_pause(self) -> None:
        """Calls `on_run_pause` on the sinks if the run just paused. Called by
        the thread that ran the run, after `_running` is cleared."""
        if self._pause_delivered.is_set():
            return
        self._delivering_thread = threading.get_ident()
        try:
            self._notify_sinks("on_run_pause", self.trace)
        finally:
            self._delivering_thread = None
            self._pause_delivered.set()

    async def _adeliver_pause(self) -> None:
        """Async counterpart to `_deliver_pause`: sinks run in a worker thread."""
        if self._pause_delivered.is_set():
            return
        if not self.trace_sinks:
            self._pause_delivered.set()
            return
        import asyncio  # imported here: keeps `import orkes.graph` light

        await asyncio.to_thread(self._deliver_pause)

    def _wait_pause_delivered(self) -> None:
        """Waits until the sinks have had `on_run_pause` for the current
        pause. A sink that resumes or stops the run from inside
        `on_run_pause` doesn't wait on itself."""
        if threading.get_ident() != self._delivering_thread:
            self._pause_delivered.wait()

    def _announce_resume(self) -> None:
        """Tells the sinks a paused run continues, and rewrites the trace file."""
        if not self.traced:
            return
        self._wait_pause_delivered()
        self._notify_sinks("on_run_resume", self.trace)
        if self.auto_save_trace:
            self.save_run_trace()

    def _settle(self, status: str, error: Optional[BaseException]) -> None:
        """Records how a traversal left the run: paused, or ended."""
        with self._lock:
            self.status = status
            if status != "STOPPED":
                # A stop request followed by an error (or one that came in
                # from another thread after the last node): not a stop.
                self._stop_request = None
                self.stop_reason = self.stop_source = None
            if status == "PAUSED":
                self._pause_run()
                return
            if self._pause_request is not None:
                # The run ended before a requested pause could take effect.
                self._pause_request = None
                self._ignore_pause_entry()
        if self.traced:
            self._end_run(status, error)

    def _interrupted(self, source: str) -> str:
        """Records a run cut short by Ctrl+C ("interrupt") or task
        cancellation ("cancelled") as a stop, not a failure. If a stop was
        already requested, that one is kept. Returns "STOPPED"."""
        with self._lock:
            self._request_stop(None, source)
        return "STOPPED"

    def _drive(self, start_edge) -> Dict:
        """Traverses from `start_edge` with the run's context set, then
        settles the run. Shared by `run()` and `resume()`."""
        if self.traced:
            token = trace_var.set(self.trace)
        run_token = run_var.set(self)
        status, error = "FAILED", None
        try:
            status = self._traverse_to_status(start_edge)
        except KeyboardInterrupt:
            status = self._interrupted("interrupt")
            raise
        except BaseException as e:
            error = e
            raise
        finally:
            run_var.reset(run_token)
            if self.traced:
                trace_var.reset(token)
            self._settle(status, error)
            if self.traced and status != "PAUSED":
                self._notify_sinks("on_run_end", self.trace)
        return self.graph_state

    async def _adrive(self, start_edge) -> Dict:
        """Async counterpart to `_drive`, shared by `arun()` and `aresume()`."""
        if self.traced:
            token = trace_var.set(self.trace)
        run_token = run_var.set(self)
        import asyncio  # imported here: keeps `import orkes.graph` light

        status, error = "FAILED", None
        try:
            status = await self._atraverse_to_status(start_edge)
        except KeyboardInterrupt:
            status = self._interrupted("interrupt")
            raise
        except asyncio.CancelledError:
            status = self._interrupted("cancelled")
            raise
        except BaseException as e:
            error = e
            raise
        finally:
            run_var.reset(run_token)
            if self.traced:
                trace_var.reset(token)
            self._settle(status, error)
            if self.traced and self.trace_sinks and status != "PAUSED":
                # A sink may wait briefly to finish sending; keep that off the event loop.
                await asyncio.to_thread(self._notify_sinks, "on_run_end", self.trace)
        return self.graph_state

    def _begin_resume(self):
        """Checks the run is paused, records the end of the pause and returns
        the edge to continue from."""
        with self._lock:
            if self.status != "PAUSED":
                raise RuntimeError(
                    f"resume() needs a paused run; this runner's status is {self.status}."
                )
            now = time.time()
            self._record_pause_edit()
            if self.traced:
                self.trace.paused_time += now - self._paused_at
                self.trace.status = "RUNNING"
                if self._pause_entry is not None:
                    self._pause_entry["resumed_at"] = now
            self._pause_entry = None
            self._paused_at = None
            self._active_source = None
            self.status = "RUNNING"
            cursor, self._cursor = self._cursor, None
        return self.nodes_pool[cursor].edge

    def _record_pause_edit(self) -> None:
        """Records changes made to `graph_state` while paused, as the pause
        entry's `state_edit`, so replaying the trace includes them. Caller
        holds `_lock`."""
        if not self.traced or self._pause_entry is None:
            return
        edit = diff_state(self._reference, self.graph_state)
        if edit:
            self._pause_entry["state_edit"] = self._limiter.update(edit, "while paused,")

    def _record_update(self, edge_trace) -> None:
        """Records what changed in the state since the last record as the
        edge's `state_update`."""
        edge_trace.state_update = self._limiter.update(
            diff_state(self._reference, self.graph_state), f"after node {edge_trace.from_node!r},")

    def _notify_sinks(self, method: str, *args) -> None:
        """Calls `method` on every trace sink. A failing sink is logged and
        skipped, so it can never break the run."""
        for sink in self.trace_sinks:
            try:
                getattr(sink, method)(*args)
            except Exception:
                logger.warning("Trace sink %r failed in %s", sink, method, exc_info=True)

    def _timed_node(self, node, input_state, edge_trace) -> Dict:
        """Runs a node, recording only its own run time as `node_elapsed`."""
        start = time.perf_counter()
        result = self._execute_node(node, input_state)
        edge_trace.node_elapsed = time.perf_counter() - start
        return result

    async def _atimed_node(self, node, input_state, edge_trace) -> Dict:
        """Async counterpart to `_timed_node`; `edge_trace` is None when untraced."""
        start = time.perf_counter()
        result = await self._aexecute_node(node, input_state)
        if edge_trace is not None:
            edge_trace.node_elapsed = time.perf_counter() - start
        return result

    def _count_pass(self, edge) -> int:
        """Counts one traversal of `edge` in this run and returns the new count.

        Raises:
            RuntimeError: If the edge exceeds its `max_passes`.
        """
        passes = self._edge_passes.get(edge.id, 0) + 1
        if passes > edge.max_passes:
            raise RuntimeError(
                f"The {_describe_edge(edge)} was traversed more than its max_passes "
                f"limit of {edge.max_passes} without reaching a stop condition. "
                f"Check the loop's exit condition, or raise max_passes if it needs more passes."
            )
        self._edge_passes[edge.id] = passes
        return passes

    def _new_edge_trace(self, edge, passes: int, input_state: Dict):
        """Creates this traversal's own trace record for `edge`.

        Copied from the edge's template with fresh lists and dicts, so
        per-traversal data (`function_traces`, `llm_traces`, `meta`) is never
        shared between traversals.
        """
        self.run_number += 1
        template = edge.edge_trace
        edge_trace = dataclasses.replace(
            template,
            to_node=list(template.to_node) if isinstance(template.to_node, list) else template.to_node,
            meta=dict(template.meta),
            state_update={},
            function_traces=[],
            llm_traces=[],
        )
        edge_trace.edge_run_number = self.run_number
        edge_trace.passes_left = edge.max_passes - passes
        if self._branch_path:
            edge_trace.meta["branch"] = "/".join(self._branch_path)
        if isinstance(edge.from_node.node, _StartNode):
            edge_trace.node_elapsed = 0.0  # START runs no function
        return edge_trace

    @staticmethod
    def _compute_has_async_components(nodes_pool: Dict[str, NodePoolItem]) -> bool:
        """Checks whether any node function or conditional gate function in the
        graph is a coroutine function.

        Computed once at init so `run()` can fail fast -- before touching
        `self.graph_state` -- rather than discovering the mismatch deep inside
        execution after earlier nodes have already mutated state.
        """
        for node_pool_item in nodes_pool.values():
            if node_pool_item.node.is_async:
                return True
            edge = node_pool_item.edge
            if isinstance(edge, ConditionalEdge) and edge.is_async_gate:
                return True
        return False

    def save_run_trace(self):
        """Saves the execution trace to a JSON file."""
        if not self.traced:
            return
        if not os.path.exists(self.traces_dir):
            os.makedirs(self.traces_dir)
        filename = os.path.join(self.traces_dir, f"trace_{self.run_id}.json")
        with open(filename, 'w', encoding='utf-8') as f:
            f.write(to_json(self.trace, indent=4))

    def visualize_trace(self):
        """Generates an HTML visualization of the execution trace."""
        if not self.traced:
            return
        if not os.path.exists(self.traces_dir):
            os.makedirs(self.traces_dir)
        base_name = f"trace_{self.run_id}_inspector.html"
        out_file = os.path.join(self.traces_dir, base_name)
        self.trace_inspector.generate_viz(to_dict(self.trace), out_file)

    def run(self, invoke_state: Dict) -> Dict:
        """Runs the graph with a given initial state.

        Args:
            invoke_state (Dict): The initial state to run the graph with.

        Returns:
            Dict: The final state of the graph after execution, or the state
                so far if a node paused the run (`status == "PAUSED"`).

        Raises:
            KeyError: If the invoke_state contains keys not defined in the graph's state.
            RuntimeError: If the graph contains an async node/gate function --
                          use `arun()` instead. Also raised if this instance is
                          already executing a run -- each concurrent execution
                          needs its own `compile()`'d instance.
            KeyboardInterrupt: Re-raised after Ctrl+C. The run is recorded
                as "STOPPED" with `stop_source == "interrupt"`, not "FAILED".
        """
        if self.has_async_components:
            raise RuntimeError(
                "This graph contains an async node function or async conditional "
                "gate function; use arun() instead of run()."
            )
        if self._running:
            raise RuntimeError(
                "This GraphRunner instance is already executing a run; each "
                "concurrent execution needs its own compile()'d instance -- "
                "e.g. [graph.compile() for _ in range(n)], not one instance "
                "reused across concurrent run()/arun() calls."
            )
        if self._supersede_pause():
            self._end_stopped_pause()
        self._running = True
        try:
            self._start_run(invoke_state)
            if self.traced:
                self._notify_sinks("on_run_start", self.trace)
            return self._drive(self.nodes_pool['START'].edge)
        finally:
            self._running = False
            self._deliver_pause()

    def resume(self) -> Dict:
        """Continues a paused run from the node after the pause.

        Same `run_id`, trace and pass counters as before the pause, so
        `max_passes` still holds across resumes. Continues from
        `graph_state` as it is now, including edits made while paused.

        Returns:
            Dict: The state when the run ends or pauses again; check `status`.

        Raises:
            RuntimeError: If the run isn't paused, or the graph has async
                functions (use `aresume()`).
        """
        if self.has_async_components:
            raise RuntimeError(
                "This graph contains an async node function or async conditional "
                "gate function; use aresume() instead of resume()."
            )
        if self._running:
            raise RuntimeError("resume() was called while this runner is executing a run.")
        start_edge = self._begin_resume()
        self._running = True
        try:
            self._announce_resume()
            return self._drive(start_edge)
        finally:
            self._running = False
            self._deliver_pause()

    async def aresume(self) -> Dict:
        """Async counterpart to `resume()`; works for any graph `arun()` can run.

        Raises:
            RuntimeError: If the run isn't paused.
        """
        if self._running:
            raise RuntimeError("aresume() was called while this runner is executing a run.")
        start_edge = self._begin_resume()
        self._running = True
        try:
            self._announce_resume()
            return await self._adrive(start_edge)
        finally:
            self._running = False
            await self._adeliver_pause()

    async def arun(self, invoke_state: Dict) -> Dict:
        """Runs the graph asynchronously with a given initial state.

        Unlike `run()`, this works for graphs with sync-only, async-only, or
        mixed node/gate functions -- sync functions are called directly (not
        offloaded to a thread), async functions are awaited.

        Args:
            invoke_state (Dict): The initial state to run the graph with.

        Returns:
            Dict: The final state of the graph after execution, or the state
                so far if a node paused the run (`status == "PAUSED"`).

        Raises:
            KeyError: If the invoke_state contains keys not defined in the graph's state.
            RuntimeError: If this instance is already executing a run -- each
                          concurrent execution needs its own `compile()`'d
                          instance.
            asyncio.CancelledError: Re-raised when the task running `arun()`
                is cancelled. The run is recorded as "STOPPED" with
                `stop_source == "cancelled"`. Ctrl+C under `asyncio.run()`
                arrives this way too: asyncio turns it into a cancellation.
        """
        if self._running:
            raise RuntimeError(
                "This GraphRunner instance is already executing a run; each "
                "concurrent execution needs its own compile()'d instance -- "
                "e.g. [graph.compile() for _ in range(n)], not one instance "
                "reused across concurrent run()/arun() calls."
            )
        if self._supersede_pause():
            import asyncio  # imported here: keeps `import orkes.graph` light

            # Sinks may wait briefly to finish sending; keep that off the event loop.
            await asyncio.to_thread(self._end_stopped_pause)
        self._running = True
        try:
            self._start_run(invoke_state)
            if self.traced:
                self._notify_sinks("on_run_start", self.trace)
            return await self._adrive(self.nodes_pool['START'].edge)
        finally:
            self._running = False
            await self._adeliver_pause()

    def traverse_graph(self, current_edge: Union[ForwardEdge, ConditionalEdge], input_state: Dict, stop_node_name: Optional[str] = None):
        """Traverses the graph, either with or without tracing.

        Args:
            current_edge (Union[ForwardEdge, ConditionalEdge]): The current edge to traverse.
            input_state (Dict): The current state of the graph.
        """
        if self.traced:
            self._traverse_traced(current_edge, input_state, stop_node_name)
        else:
            self._traverse_untraced(current_edge, input_state, stop_node_name)

    def _execute_node(self, node, input_state) -> Dict:
        """Executes a node, passing along pending branch results if it's an
        `AggregationNode`.

        `_run_parallel_branches` computes branch results one loop iteration
        before the aggregation node is actually executed (it's just the
        `from_node` of the *next* edge at that point), so the pending
        results are handed off via `self._pending_branch_results` rather
        than a direct argument.
        """
        self._active_source = f"node:{node.name}"
        if isinstance(node, AggregationNode):
            # Empty when the node is reached without going through its fork
            # (e.g. a loop back into it).
            branch_results = self._pending_branch_results or {}
            self._pending_branch_results = None
            return _check_node_result(node, node.execute(input_state, branch_results))
        return _check_node_result(node, node.execute(input_state))

    def _run_parallel_branches(self, current_edge) -> Dict[str, Dict]:
        """Runs each parallel branch against its own isolated copy of the state.

        Every branch starts from a deep copy of the same snapshot (taken once,
        before any branch runs) rather than from whatever the previous branch
        happened to leave behind, and each branch's copy is independently deep
        -copied so in-place mutations (e.g. `state['x'].append(...)`) in one
        branch can never leak into another.

        Nothing is merged back into `graph_state` automatically -- the
        aggregation node receives the pre-fork state as its own input, plus
        every branch's independent final state (keyed by that branch's entry
        node name) if it opts in via a second parameter. It decides explicitly
        what survives.

        Returns:
            Dict[str, Dict]: Each branch's final state, keyed by the name of
                the node the branch started at.
        """
        base_state = copy.deepcopy(self.graph_state)
        branch_results = {}
        for to_node_item in current_edge.to_nodes:
            branch_start_edge = self.nodes_pool[to_node_item.node.name].edge
            outer_graph_state = self.graph_state
            outer_reference = self._reference
            self.graph_state = copy.deepcopy(base_state)
            if self.traced:
                # base_state is private and never changed, so the branch's
                # reference can share its values.
                self._reference = dict(base_state)
            self._branch_path.append(to_node_item.node.name)
            try:
                self.traverse_graph(branch_start_edge, self.graph_state.copy(), stop_node_name=current_edge.aggregation_node.node.name)
                branch_results[to_node_item.node.name] = self.graph_state
            finally:
                self._branch_path.pop()
                self.graph_state = outer_graph_state
                self._reference = outer_reference

        return branch_results

    async def _aexecute_node(self, node, input_state) -> Dict:
        """Async counterpart to `_execute_node` -- awaits `node.aexecute(...)`,
        which itself handles sync and async node functions uniformly.
        """
        self._active_source = f"node:{node.name}"
        if isinstance(node, AggregationNode):
            branch_results = self._pending_branch_results or {}
            self._pending_branch_results = None
            return _check_node_result(node, await node.aexecute(input_state, branch_results))
        return _check_node_result(node, await node.aexecute(input_state))

    async def _arun_parallel_branches(self, current_edge) -> Dict[str, Dict]:
        """Async counterpart to `_run_parallel_branches`.

        Branches are still awaited one at a time, sequentially -- not via
        `asyncio.gather` -- so the existing swap-and-restore pattern on
        `self.graph_state` remains valid without further changes. True
        concurrent branch execution would require refactoring away from this
        shared-instance-state model and is out of scope here.
        """
        base_state = copy.deepcopy(self.graph_state)
        branch_results = {}
        for to_node_item in current_edge.to_nodes:
            branch_start_edge = self.nodes_pool[to_node_item.node.name].edge
            outer_graph_state = self.graph_state
            outer_reference = self._reference
            self.graph_state = copy.deepcopy(base_state)
            if self.traced:
                # base_state is private and never changed, so the branch's
                # reference can share its values.
                self._reference = dict(base_state)
            self._branch_path.append(to_node_item.node.name)
            try:
                await self.atraverse_graph(branch_start_edge, self.graph_state.copy(), stop_node_name=current_edge.aggregation_node.node.name)
                branch_results[to_node_item.node.name] = self.graph_state
            finally:
                self._branch_path.pop()
                self.graph_state = outer_graph_state
                self._reference = outer_reference

        return branch_results

    async def atraverse_graph(self, current_edge: Union[ForwardEdge, ConditionalEdge], input_state: Dict, stop_node_name: Optional[str] = None):
        """Async counterpart to `traverse_graph`.

        A single method that branches internally on `self.traced` for the
        tracing-only bookkeeping, mirroring the shape of `_traverse_traced`
        while folding in the untraced case as a conditional -- rather than
        duplicating both existing sync methods into separate async copies.

        Args:
            current_edge (Union[ForwardEdge, ConditionalEdge]): The edge to start traversal from.
            input_state (Dict): The current state of the graph.
            stop_node_name (Optional[str]): The name of the node at which to stop traversal.

        Raises:
            RuntimeError: If an edge is traversed more than the maximum allowed times.
        """
        while True:
            current_node = current_edge.from_node.node
            # Checked before the branch-end return, so a stop in a branch's
            # last node still keeps the remaining sibling branches from running.
            if self._stop_request is not None:
                raise _RunStopped
            if stop_node_name and current_node.name == stop_node_name:
                return
            # Pauses take effect only at the top level: a pause inside a
            # parallel branch waits for every branch, then lands here,
            # before the aggregation node.
            if self._pause_request is not None and stop_node_name is None:
                self._cursor = current_node.name
                return

            edge_token = edge_id_var.set(current_edge.id) if self.traced else None
            try:
                passes = self._count_pass(current_edge)

                edge_trace = None
                edge_trace_token = None
                start = None
                recorded = False
                if self.traced:
                    edge_trace = self._new_edge_trace(current_edge, passes, input_state)
                    start = time.time()
                    edge_trace.started_at = start
                    edge_trace_token = edge_trace_var.set(edge_trace)

                try:
                    if current_edge.edge_type == "__forward__":
                        if not isinstance(current_node, _StartNode):
                            result = await self._atimed_node(current_node, input_state, edge_trace)
                            self.graph_state.update(result)

                        next_edge = current_edge.to_node.edge
                        next_node = current_edge.to_node.node
                    elif current_edge.edge_type == "__conditional__":
                        result = await self._atimed_node(current_node, input_state, edge_trace)
                        self.graph_state.update(result)

                        gate_function = current_edge.gate_function
                        condition = current_edge.condition
                        self._active_source = f"gate:{current_node.name}"
                        if current_edge.is_async_gate:
                            result_gate = await gate_function(self.graph_state)
                        else:
                            result_gate = gate_function(self.graph_state)
                        if result_gate not in condition:
                            raise KeyError(
                                f"Gate function on node '{current_node.name}' returned {result_gate!r}, "
                                f"which is not a valid key in its condition map {list(condition.keys())}."
                            )

                        next_node_name = condition[result_gate]

                        next_node = self.nodes_pool[next_node_name].node
                        next_edge = self.nodes_pool[next_node_name].edge
                        if self.traced:
                            edge_trace.to_node = next_node_name
                    elif current_edge.edge_type == "__parallel__":
                        if not isinstance(current_node, _StartNode):
                            result = await self._atimed_node(current_node, input_state, edge_trace)
                            self.graph_state.update(result)

                        if self.traced:
                            # Record the parallel branch starting points in the trace
                            edge_trace.to_node = [node_item.node.name for node_item in current_edge.to_nodes]
                            edge_trace.meta["aggregation_node"] = current_edge.aggregation_node.node.name
                            # The fork node's change, recorded before the
                            # branches start from it.
                            self._record_update(edge_trace)
                            recorded = True

                        self._pending_branch_results = await self._arun_parallel_branches(current_edge)

                        # After all parallel branches are (sequentially) traversed,
                        # the control flow should move to the aggregation node.
                        next_node = current_edge.aggregation_node.node
                        next_edge = current_edge.aggregation_node.edge
                except _RunStopped:
                    raise
                except BaseException as e:
                    if self.traced:
                        edge_trace.error = _format_error(e)
                    raise
                finally:
                    if self.traced:
                        edge_trace_var.reset(edge_trace_token)
                        if not recorded:
                            self._record_update(edge_trace)
                        # Recorded even on failure, so the failing edge shows in the trace.
                        edge_trace.elapsed = time.time() - start
                        self.trace.edges_trace.append(edge_trace)
                        if self.trace_sinks:
                            self._notify_sinks("on_edge", edge_trace)
            except _RunStopped:
                raise
            except BaseException:
                # Innermost edge wins: a failing branch is named, not its parallel edge.
                if self._failed_node is None:
                    self._failed_node = current_node.name
                raise
            finally:
                if self.traced:
                    edge_id_var.reset(edge_token)

            if isinstance(next_node, _EndNode):
                return

            current_edge = next_edge
            input_state = self.graph_state.copy()

    def _traverse_untraced(self, current_edge: Union[ForwardEdge, ConditionalEdge], input_state: Dict, stop_node_name: Optional[str] = None):
        """Iteratively traverses the graph without tracing.

        Each step's next edge/state is fed back into the loop rather than
        recursed into, so a long-running loop (many conditional-edge passes)
        doesn't grow the Python call stack and can't hit `RecursionError`.
        Only genuinely nested traversals -- parallel branches, which each
        start their own bounded call into `traverse_graph` -- still recurse.

        Args:
            current_edge (Union[ForwardEdge, ConditionalEdge]): The edge to start traversal from.
            input_state (Dict): The current state of the graph.
            stop_node_name (Optional[str]): The name of the node at which to stop traversal.

        Raises:
            RuntimeError: If an edge is traversed more than the maximum allowed times.
        """
        while True:
            current_node = current_edge.from_node.node
            # Checked before the branch-end return, so a stop in a branch's
            # last node still keeps the remaining sibling branches from running.
            if self._stop_request is not None:
                raise _RunStopped
            if stop_node_name and current_node.name == stop_node_name:
                return
            # Pauses take effect only at the top level: a pause inside a
            # parallel branch waits for every branch, then lands here,
            # before the aggregation node.
            if self._pause_request is not None and stop_node_name is None:
                self._cursor = current_node.name
                return

            self._count_pass(current_edge)

            if current_edge.edge_type == "__forward__":
                if not isinstance(current_node, _StartNode):
                    result = self._execute_node(current_node, input_state)
                    self.graph_state.update(result)

                next_edge = current_edge.to_node.edge
                next_node = current_edge.to_node.node
            elif current_edge.edge_type == "__conditional__":
                result = self._execute_node(current_node, input_state)
                self.graph_state.update(result)

                gate_function = current_edge.gate_function
                condition = current_edge.condition
                self._active_source = f"gate:{current_node.name}"
                result_gate = gate_function(self.graph_state)
                if result_gate not in condition:
                    raise KeyError(
                        f"Gate function on node '{current_node.name}' returned {result_gate!r}, "
                        f"which is not a valid key in its condition map {list(condition.keys())}."
                    )

                next_node_name = condition[result_gate]

                next_node = self.nodes_pool[next_node_name].node
                next_edge = self.nodes_pool[next_node_name].edge
            elif current_edge.edge_type == "__parallel__":
                if not isinstance(current_node, _StartNode):
                    result = self._execute_node(current_node, input_state)
                    self.graph_state.update(result)

                self._pending_branch_results = self._run_parallel_branches(current_edge)

                # After all parallel branches are (sequentially) traversed,
                # the control flow should move to the aggregation node.
                # The 'next_edge' should be the one coming *out* of the aggregation node.
                next_node = current_edge.aggregation_node.node
                next_edge = current_edge.aggregation_node.edge

            if isinstance(next_node, _EndNode):
                return

            current_edge = next_edge
            input_state = self.graph_state.copy()

    def _traverse_traced(self, current_edge: Union[ForwardEdge, ConditionalEdge], input_state: Dict, stop_node_name: Optional[str] = None):
        """Iteratively traverses the graph with tracing.

        See `_traverse_untraced` for why this loops instead of recursing.
        `edge_id_var`/`edge_trace_var` are still set/reset once per edge, just
        within the loop body rather than across a recursive call, so LLM
        traces recorded during a node's execution still attach to the
        correct edge.

        Args:
            current_edge (Union[ForwardEdge, ConditionalEdge]): The edge to start traversal from.
            input_state (Dict): The current state of the graph.
            stop_node_name (Optional[str]): The name of the node at which to stop traversal.

        Raises:
            RuntimeError: If an edge is traversed more than the maximum allowed times.
        """
        while True:
            current_node = current_edge.from_node.node
            # Checked before the branch-end return, so a stop in a branch's
            # last node still keeps the remaining sibling branches from running.
            if self._stop_request is not None:
                raise _RunStopped
            if stop_node_name and current_node.name == stop_node_name:
                return
            # Pauses take effect only at the top level: a pause inside a
            # parallel branch waits for every branch, then lands here,
            # before the aggregation node.
            if self._pause_request is not None and stop_node_name is None:
                self._cursor = current_node.name
                return

            edge_token = edge_id_var.set(current_edge.id)
            try:
                passes = self._count_pass(current_edge)
                edge_trace = self._new_edge_trace(current_edge, passes, input_state)
                start = time.time()
                edge_trace.started_at = start
                edge_trace_token = edge_trace_var.set(edge_trace)
                recorded = False
                try:
                    if current_edge.edge_type == "__forward__":
                        if not isinstance(current_node, _StartNode):
                            result = self._timed_node(current_node, input_state, edge_trace)
                            self.graph_state.update(result)

                        next_edge = current_edge.to_node.edge
                        next_node = current_edge.to_node.node
                    elif current_edge.edge_type == "__conditional__":
                        result = self._timed_node(current_node, input_state, edge_trace)
                        self.graph_state.update(result)

                        gate_function = current_edge.gate_function
                        condition = current_edge.condition
                        self._active_source = f"gate:{current_node.name}"
                        result_gate = gate_function(self.graph_state)
                        if result_gate not in condition:
                            raise KeyError(
                                f"Gate function on node '{current_node.name}' returned {result_gate!r}, "
                                f"which is not a valid key in its condition map {list(condition.keys())}."
                            )

                        next_node_name = condition[result_gate]

                        next_node = self.nodes_pool[next_node_name].node
                        next_edge = self.nodes_pool[next_node_name].edge
                        edge_trace.to_node = next_node_name
                    elif current_edge.edge_type == "__parallel__":
                        if not isinstance(current_node, _StartNode):
                            result = self._timed_node(current_node, input_state, edge_trace)
                            self.graph_state.update(result)

                        # Record the parallel branch starting points in the trace
                        edge_trace.to_node = [node_item.node.name for node_item in current_edge.to_nodes]
                        edge_trace.meta["aggregation_node"] = current_edge.aggregation_node.node.name
                        # The fork node's change, recorded before the branches
                        # start from it.
                        self._record_update(edge_trace)
                        recorded = True

                        self._pending_branch_results = self._run_parallel_branches(current_edge)

                        # After all parallel branches are (sequentially) traversed,
                        # the control flow should move to the aggregation node.
                        next_node = current_edge.aggregation_node.node
                        next_edge = current_edge.aggregation_node.edge
                except _RunStopped:
                    raise
                except BaseException as e:
                    edge_trace.error = _format_error(e)
                    raise
                finally:
                    edge_trace_var.reset(edge_trace_token)
                    if not recorded:
                        self._record_update(edge_trace)
                    # Recorded even on failure, so the failing edge shows in the trace.
                    edge_trace.elapsed = time.time() - start
                    self.trace.edges_trace.append(edge_trace)
                    if self.trace_sinks:
                        self._notify_sinks("on_edge", edge_trace)
            except _RunStopped:
                raise
            except BaseException:
                # Innermost edge wins: a failing branch is named, not its parallel edge.
                if self._failed_node is None:
                    self._failed_node = current_node.name
                raise
            finally:
                edge_id_var.reset(edge_token)

            if isinstance(next_node, _EndNode):
                return

            current_edge = next_edge
            input_state = self.graph_state.copy()
