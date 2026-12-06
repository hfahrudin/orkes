from dataclasses import dataclass, field
from typing import Optional, TYPE_CHECKING, Union, List, Dict, Any
from orkes.shared.schema import OrkesMessagesSchema, RequestSchema

if TYPE_CHECKING:
    from orkes.graph.unit import Node, Edge

@dataclass(kw_only=True, eq=False)
class NodePoolItem:
    """
    Represents an item in the node pool, which is a collection of nodes and their
    associated edges within the graph. Each item encapsulates a node and an optional
    edge, defining a step in the graph's execution path.

    Attributes:
        node (Node): The node in the graph.
        edge (Optional[Union[Edge, str]]): The edge originating from the node.
                                           It can be an `Edge` object or a string
                                           identifier. Defaults to None if there's
                                           no outgoing edge from this node.
    """
    node: "Node"
    edge: Optional[Union["Edge", str]] = None

@dataclass(kw_only=True)
class NodeTrace:
    """
    Represents the trace of a single node's execution within the graph. It captures
    key information about the node for logging, debugging, and visualization purposes.

    Attributes:
        node_name (str): The name of the node.
        node_id (str): The unique identifier of the node.
        node_description (Optional[str]): A description of the node's function.
                                          Defaults to None.
        meta (dict): A dictionary for storing any additional metadata related to the
                     node, such as its type or properties.
    """
    node_name: str
    node_id: str
    node_description: Optional[str] = None
    meta: dict

@dataclass(kw_only=True)
class LLMTraceSchema:
    """
    Represents the input and output of an LLM interaction for tracking purposes.

    Attributes:
        call_number (int | None): The call's number within the run (1, 2, ...),
            in the order calls were made.
        messages (dict): What the call was sent, depending on the client's
            `trace_messages`: `{"messages": [...]}` with every message
            (`"full"`); `{"messages": [new ones], "from_call": n, "keep": k}`,
            meaning the first `k` messages of call `n` followed by these
            (`"new"`, the default); or `{"count": n}` (`"none"`). Use
            `orkes.graph.llm_messages_at(trace, call_number)` for the full list.
        tools (list[dict] | dict | None): The tools provided to the LLM, or
            `{"same_as_call": n}` when they're the same as call `n`'s.
        parsed_response (RequestSchema): The parsed response from the LLM.
        model (str): The name of the model used.
        settings (Optional[Dict]): Any additional settings used for the request.
    """
    call_number: Optional[int] = None
    messages: dict
    tools: Union[List[Dict], Dict, None] = None
    parsed_response: RequestSchema
    model: str
    settings: Optional[Dict] = None


@dataclass(kw_only=True)
class FunctionTraceSchema:
    """
    Represents the trace of a single function's execution, capturing its inputs,
    output, and timing.

    Attributes:
        function_name (str): The name of the traced function.
        input_args (tuple): The positional arguments passed to the function.
        input_kwargs (dict): The keyword arguments passed to the function.
        return_value (Any): The value returned by the function.
        elapsed (float): The Unix timestamp when the function execution finished.
    """
    function_name: str
    input_args: tuple
    input_kwargs: dict
    return_value: Any
    elapsed: float

@dataclass(kw_only=True)
class EdgeTrace:
    """
    Represents the trace of a single edge traversal during a graph execution.

    This model captures when and how an edge was traversed, including execution
    order, timing information, and optional runtime metadata. It provides
    fine-grained visibility into control flow between nodes.

    Attributes:
        edge_id (str): Unique identifier of the edge.
        edge_run_number (int): Sequential number indicating how many times this edge
            has been traversed during the current run.
        from_node (str): Name of the source node where the edge originates.
        to_node (Union[str, List[str]]): Name of the destination node(s).
        passes_left (int): Remaining number of allowed traversals before the edge
            reaches its maximum pass limit.
        edge_type (str | None): Type of edge (e.g., "__forward__", "__conditional__").
        elapsed (float): Elapsed time in seconds since the start of the run when
            this edge was traversed.
        state_update (dict): What the step changed in the state, as
            `{"set": {key: value}, "append": {key: [items]}, "remove": [keys]}`
            with only the parts that apply (`{}` if nothing changed).
            `append` holds items added to the end of a list. Use
            `orkes.graph.state_at(trace, i)` for the state before a step.
        meta (dict): Additional metadata associated with this edge traversal.
            `meta["branch"]` names the parallel branch the step ran in (its
            entry node; "outer/inner" when nested); its `state_update`
            applies to that branch's own state.
        llm_traces (list[LLMTraceSchema]): A list of LLM traces that occurred
                                           during this edge's execution.
        function_traces (list[FunctionTraceSchema]): A list of function traces
                                                     that occurred during this
                                                     edge's execution.
        error (str | None): The exception raised while traversing this edge,
            as "ExceptionType: message", or None if it succeeded.
        started_at (float | None): Unix time (seconds) when the traversal started.
        node_elapsed (float | None): Seconds spent in the source node's function
            only (not the conditional gate or parallel branches). None if the
            node never finished.
    """
    edge_id: str
    edge_run_number: int
    from_node: str
    to_node: Union[str, List[str]]
    passes_left: int
    edge_type: Union[str, None]
    elapsed: float
    state_update: dict = field(default_factory=dict)
    meta: dict
    function_traces: List[FunctionTraceSchema] = field(default_factory=list)
    llm_traces: List[LLMTraceSchema] = field(default_factory=list)
    error: Optional[str] = None
    started_at: Optional[float] = None
    node_elapsed: Optional[float] = None


@dataclass(kw_only=True)
class TracesSchema:
    """
    Represents the complete execution trace of a graph run.

    This schema aggregates all node and edge traces for a single graph execution,
    along with execution metadata such as timing and status. It provides a
    comprehensive, ordered record of how the graph was executed.

    Attributes:
        graph_name (str): The name of the executed graph.
        graph_description (str): A description of the executed graph.   
        run_id (str): The unique identifier for this execution run.
        start_time (float): The Unix timestamp (in seconds) indicating when the
            execution started.
        elapsed_time (float): Total execution duration in seconds, wall-clock
            from start to end (paused time included; see `paused_time`).
        status (str): "RUNNING" while the run is in progress, "PAUSED" while
            it waits for `resume()`, then "FINISHED", "FAILED" or "STOPPED".
        nodes_trace (list[NodeTrace]): Traces for all nodes executed during the run.
        edges_trace (list[EdgeTrace]): Traces for all edges traversed during the run.
        error (str | None): The exception that failed the run, as
            "ExceptionType: message", a newline and the traceback (capped at
            8 KB), or None if it finished.
        failed_node (str | None): The source node of the edge in progress when
            the run failed, or None if it finished.
        initial_state (dict | None): The state the run started with. Each
            edge's `state_update` applies on top of it; `state_at()` replays
            them.
        final_state (dict | None): The graph state when the run ended (the
            run's output, or the state at the failure or stop). While paused,
            the state so far. None while running.
        stop_reason (Any): The reason given to `stop()`, or None.
        stop_source (str | None): Who stopped the run: "node:<name>",
            "gate:<name>", "external" (a runner method called from outside
            the run), "interrupt" (Ctrl+C), "cancelled" (task cancellation),
            "superseded" (a new run started while paused), or None if it
            wasn't stopped.
        pause_reason (Any): The reason given to the current or last `pause()`.
        pause_source (str | None): Who asked for the current or last pause:
            "node:<name>", "gate:<name>" or "external".
        paused_time (float): Total seconds spent paused.
            `elapsed_time - paused_time` is the active time.
        pauses (list[dict]): Every pause request, in order, as
            `{at, reason, source, resumed_at, ignored}`. `ignored` is True for
            a request that never took effect (a second request before the
            first took effect, one overruled by a stop, or one made in the
            last node); those have no `resumed_at`. A pause that took effect
            also has `after_edge` (the `edge_run_number` of the last edge
            before it) and, if `graph_state` was changed while paused,
            `state_edit` (same format as `state_update`).
    """
    graph_name: str
    graph_description: str
    run_id: str
    start_time: float = 0.0
    elapsed_time: float = 0.0
    status: str = "RUNNING"
    nodes_trace: list[NodeTrace]
    edges_trace: list[EdgeTrace]
    error: Optional[str] = None
    failed_node: Optional[str] = None
    initial_state: Optional[dict] = None
    final_state: Optional[dict] = None
    stop_reason: Any = None
    stop_source: Optional[str] = None
    pause_reason: Any = None
    pause_source: Optional[str] = None
    paused_time: float = 0.0
    pauses: list[dict] = field(default_factory=list)
