from typing import Callable, Union, Dict, List, Optional
from orkes.graph.utils import function_assertion, is_typeddict_class
from orkes.graph.unit import Node, Edge, ForwardEdge, ConditionalEdge, _StartNode, _EndNode, ParallelEdge, AggregationNode
from orkes.graph.schema import NodePoolItem
from orkes.graph.runner import GraphRunner
from orkes.graph.trace_state import DEFAULT_TRACE_LIMIT
import uuid

class OrkesGraph:
    """A class to represent a stateful graph for orchestrating multi-agent workflows.

    The OrkesGraph allows you to define a graph of nodes, where each node is a function
    that operates on a shared state. The graph can have a single start and end point,
    and nodes can be connected with forward or conditional edges.

    Attributes:
        state (type): The TypedDict class that defines the shared state of the graph.
        name (str): The name of the graph.
        description (str): A description of the graph.
        traced (bool): Whether to trace the graph execution.

    Example:
        >>> from typing import TypedDict, List
        >>>
        >>> class MyState(TypedDict):
        ...     messages: List[str]
        ...
        >>> def node1(state: MyState) -> MyState:
        ...     state['messages'].append("Hello from node1")
        ...     return state
        ...
        >>> def node2(state: MyState) -> MyState:
        ...     state['messages'].append("Hello from node2")
        ...     return state
        ...
        >>> graph = OrkesGraph(state=MyState)
        >>> graph.add_node("node1", node1)
        >>> graph.add_node("node2", node2)
        >>> graph.add_edge(graph.START, "node1")
        >>> graph.add_edge("node1", "node2")
        >>> graph.add_edge("node2", graph.END)
        >>> compiled_graph = graph.compile()
        >>> result = compiled_graph.run({"messages": []})
        >>> print(result)
        {'messages': ['Hello from node1', 'Hello from node2']}
    """

    def __init__(self, state, name: str = "default_graph", description: str = "", traced: bool = True, trace_sinks: Optional[List] = None, trace_limit: Optional[int] = DEFAULT_TRACE_LIMIT):
        """Initializes an OrkesGraph.

        Args:
            state (type): The TypedDict class that defines the shared state of the graph.
            name (str, optional): The name of the graph. Defaults to "default_graph".
            description (str, optional): A description of the graph. Defaults to "".
            traced (bool, optional): Whether to trace the graph execution. Defaults to True.
            trace_sinks (list, optional): Objects that receive each run's trace as it
                happens, e.g. `orkes.exporters.watcher.WatcherSink`. Requires `traced=True`.
            trace_limit (int, optional): Largest size, in bytes, of one value the
                trace records (a state value, list item, LLM message field or
                traced function argument). A bigger one is recorded as
                `{"_truncated": True, "size": ..., "type": ..., "preview"/"length": ...}`;
                the state itself is never changed. Defaults to 256 KB; `None`
                records everything.

        Raises:
            TypeError: If the state is not a TypedDict class.
            ValueError: If `trace_sinks` is given with `traced=False`.
        """
        self.state = state
        self.name = name
        self.traced = traced
        if trace_sinks and not traced:
            raise ValueError("trace_sinks need tracing; remove traced=False to use them.")
        self.trace_sinks = list(trace_sinks or [])
        self.trace_limit = trace_limit
        self.description = description
        self.id = "graph_" + str(uuid.uuid4())
        self.START = _StartNode(self.state)
        self.END = _EndNode(self.state)
        self._nodes_pool: Dict[str, NodePoolItem] = {
            "START": NodePoolItem(node=self.START),
            "END": NodePoolItem(node=self.END)
        }
        self._edges_pool: List[Edge] = []
        if not is_typeddict_class(state):
            raise TypeError("Expected a TypedDict class")
        self.state = state
        self._freeze = False

    def add_node(self, name: str, func: Callable):
        """Adds a node to the graph.

        Args:
            name (str): The name of the node. Must be unique.
            func (Callable): The function associated with the node. This function must
                         accept a parameter of the same type as the graph's state.

        Raises:
            RuntimeError: If the graph has been compiled.
            ValueError: If a node with the same name already exists.
            TypeError: If the function signature does not match the graph state.
        """
        if self._freeze:
            raise RuntimeError("Cannot modify after compile")

        if name in self._nodes_pool:
            raise ValueError(f"Agent '{name}' already exists.")

        if not function_assertion(func, self.state):
            raise TypeError(
                f"No parameter of 'node' has type matching Graph State ({self.state})."
            )
        self._nodes_pool[name] = NodePoolItem(node=Node(name, func, self.state))

    def add_edge(self, from_node: Union[str, _StartNode], to_node: Union[str, _EndNode], max_passes: int = 25) -> None:
        """Adds a forward edge between two nodes.

        Args:
            from_node (Union[str, _StartNode]): The starting node of the edge.
            to_node (Union[str, _EndNode]): The ending node of the edge.
            max_passes (int, optional): The maximum number of times this edge can be
                                      traversed. Defaults to 25.

        Raises:
            RuntimeError: If the graph has been compiled.
        """
        if self._freeze:
            raise RuntimeError("Cannot modify after compile")

        from_node_item = self._validate_from_node(from_node)
        to_node_item = self._validate_to_node(to_node)
        edge = ForwardEdge(from_node_item, to_node_item, max_passes=max_passes)
        self._nodes_pool[from_node_item.node.name].edge = edge
        self._edges_pool.append(edge)
        if to_node_item == self._nodes_pool['END']:
            # A special token to indicate that the graph has reached its end.
            to_node_item.edge = "<END GRAPH TOKEN>"

    def add_conditional_edge(self, from_node: Union[str, _StartNode], gate_function: Callable, condition: Dict[str, str], max_passes: int = 25):
        """Adds a conditional edge from a node.

        The `gate_function` determines which branch to take based on its return value.
        The `condition` dictionary maps the return values of the `gate_function` to
        the next node.

        Args:
            from_node (Union[str, _StartNode]): The starting node of the edge.
            gate_function (Callable): A function that returns a string indicating which
                                    branch to take.
            condition (Dict[str, str]): A dictionary mapping the return values of the
                                      `gate_function` to the next node.
            max_passes (int, optional): The maximum number of times this edge can be
                                      traversed. Defaults to 25.

        Raises:
            RuntimeError: If the graph has been compiled.
            TypeError: If the gate_function's signature does not match the graph state.
        """
        if self._freeze:
            raise RuntimeError("Cannot modify after compile")

        from_node_item = self._validate_from_node(from_node)

        if not function_assertion(gate_function, self.state):
            raise TypeError(
                f"No parameter of 'gate_function' has type matching Graph State ({self.state})."
            )

        self._validate_condition(condition)

        edge = ConditionalEdge(from_node_item, gate_function, condition, max_passes=max_passes)
        self._edges_pool.append(edge)
        self._nodes_pool[from_node_item.node.name].edge = edge
        if "END" in condition.values():
            self._nodes_pool["END"].edge = "<END GRAPH TOKEN>"

    def add_parallel_edges(self, from_node: Union[str, _StartNode], to_nodes: List[str], aggregation_node: str, max_passes: int = 25):
        """Adds a parallel edge that splits into multiple branches.

        Creates one branch starting at each node in `to_nodes`. Each branch gets
        its own deep copy of the state, and the branches run one after another
        (not concurrently), under both `run()` and `arun()`. All branches must be
        able to reach the specified `aggregation_node`.

        Args:
            from_node (Union[str, _StartNode]): The node from which the parallel branches originate.
            to_nodes (List[str]): A list of node names, where each name is the start of a parallel branch.
            aggregation_node (str): The name of the node where all parallel branches must eventually converge.
            max_passes (int, optional): The maximum number of times this edge can be traversed. Defaults to 25.

        Raises:
            RuntimeError: If the graph has been compiled.
            ValueError: If any of the provided node names do not exist, or if a parallel
                        branch cannot reach the aggregation node.
        """
        if self._freeze:
            raise RuntimeError("Cannot modify after compile")

        # Validate from_node
        from_node_item = self._validate_from_node(from_node)

        # Validate to_nodes
        to_node_items = []
        for to_node_name in to_nodes:
            if to_node_name not in self._nodes_pool:
                raise ValueError(f"To node '{to_node_name}' in to_nodes does not exist.")
            to_node_items.append(self._nodes_pool[to_node_name])
        
        # Validate aggregation_node
        if aggregation_node not in self._nodes_pool:
            raise ValueError(f"Aggregation node '{aggregation_node}' does not exist.")
        aggregation_node_item = self._nodes_pool[aggregation_node]

        # Promote the node in place to an AggregationNode so the runner knows
        # to offer it each branch's independent result. Mutating `.node`
        # (rather than replacing the NodePoolItem) preserves identity for any
        # edge that already references this NodePoolItem.
        if not isinstance(aggregation_node_item.node, AggregationNode):
            existing = aggregation_node_item.node
            aggregation_node_item.node = AggregationNode(existing.name, existing.func, existing.graph_state)

        edge = ParallelEdge(from_node_item, to_node_items, aggregation_node_item, max_passes=max_passes)
        self._edges_pool.append(edge)
        self._nodes_pool[from_node_item.node.name].edge = edge


    def _validate_condition(self, condition: Dict[str, Union[str, Node]]):
        """Validates the condition dictionary for a conditional edge.

        Args:
            condition (Dict[str, Union[str, Node]]): The condition dictionary.

        Raises:
            ValueError: If a condition branch points to a non-existent node.
            TypeError: If a condition branch maps to an invalid type.
        """
        for key, target in condition.items():
            # If the target is a string, it must be a registered node.
            if isinstance(target, str):
                if target not in self._nodes_pool:
                    raise ValueError(
                        f"Condition branch '{key}' points to node '{target}', "
                        f"but that node does not exist in the workflow."
                    )
            # If it's END or a Node object, it's not allowed.
            elif isinstance(target, Node):
                raise TypeError(
                    f"Condition branch '{key}' must map to a str (node name), "
                    f"a Node object, or END. Got {type(target).__name__}"
                )

    def _validate_from_node(self, from_node: Union[str, _StartNode]):
        """Validates the 'from_node' of an edge.

        Args:
            from_node (Union[str, _StartNode]): The starting node of the edge.

        Returns:
            NodePoolItem: The node pool item for the 'from_node'.

        Raises:
            RuntimeError: If the graph has been compiled or if the edge is already assigned.
            TypeError: If 'from_node' is not a string or the START node.
            ValueError: If 'from_node' does not exist.
        """
        if self._freeze:
            raise RuntimeError("Cannot modify after compile")

        if not (isinstance(from_node, str) or from_node is self.START):
            raise TypeError(f"'from_node' must be str or START, got {type(from_node)}")

        # TODO: The node should return the graph.

        if isinstance(from_node, str):
            if from_node not in self._nodes_pool:
                raise ValueError(f"From node '{from_node}' does not exist")
            from_node_item = self._nodes_pool[from_node]
        else:
            from_node_item = self._nodes_pool['START']

        if from_node_item.edge is not None:
            raise RuntimeError("Edge already assigned to this node.")

        return from_node_item

    def _validate_to_node(self, to_node: Union[str, _EndNode]):
        """Validates the 'to_node' of an edge.

        Args:
            to_node (Union[str, _EndNode]): The ending node of the edge.

        Returns:
            NodePoolItem: The node pool item for the 'to_node'.

        Raises:
            TypeError: If 'to_node' is not a string or the END node.
            ValueError: If 'to_node' does not exist.
        """
        if not (isinstance(to_node, str) or to_node is self.END):
            raise TypeError(f"'to_node' must be str or END, got {type(to_node)}")

        if isinstance(to_node, str):
            if to_node not in self._nodes_pool:
                raise ValueError(f"To node '{to_node}' does not exist")
            to_node_item = self._nodes_pool[to_node]
        else:
            to_node_item = self._nodes_pool['END']
        return to_node_item

    def compile(self):
        """Compiles the graph, making it ready for execution.

        This method checks the integrity of the graph, ensuring that all nodes have
        edges and that the start and end points are properly configured. Once compiled,
        the graph becomes immutable.

        Returns:
            GraphRunner: An object that can run the compiled graph.

        Raises:
            RuntimeError: If the graph entry or end point is not assigned, or if a node has an empty edge.
        """
        # Check if the start point is connected.
        if not self._nodes_pool['START'].edge:
            raise RuntimeError("The Graph entry point is not assigned")

        # Check if the end point is connected.
        if not self._nodes_pool['END'].edge:
            raise RuntimeError("The Graph end point is not assigned")

        # Ensure all edges have a destination.
        for edge in self._edges_pool:
            if edge.edge_type == "__forward__":
                if not edge.to_node:
                    raise RuntimeError(f"Edge {edge.id} do not have node destination")
            elif edge.edge_type == "__parallel__":
                aggregation_node_name = edge.aggregation_node.node.name
                for to_node_item in edge.to_nodes:
                    to_node_name = to_node_item.node.name
                    if not self.can_reach_node(to_node_name, aggregation_node_name):
                        raise ValueError(
                            f"Validation failed: Parallel branch starting at '{to_node_name}' "
                            f"cannot reach the aggregation node '{aggregation_node_name}'."
                        )
                agg_node = edge.aggregation_node.node
                if isinstance(agg_node, AggregationNode) and not agg_node.accepts_branch_results:
                    raise TypeError(
                        f"Aggregation node '{agg_node.name}' must accept a `branch_results` "
                        f"parameter: `def {agg_node.name}(state, branch_results): ...`. "
                        f"A ParallelEdge forks state into independent copies per branch and "
                        f"does not auto-merge them back -- without `branch_results`, the "
                        f"aggregation node has no way to see what each branch produced, so "
                        f"any of their state changes would be silently lost. You don't have "
                        f"to use `branch_results` inside the function (e.g. `return state` "
                        f"is fine if you're intentionally discarding branch output), but the "
                        f"parameter must be declared so that choice is explicit rather than "
                        f"accidental."
                    )
            # TODO: Add checks for conditional edges.
            elif edge.edge_type == "__conditional__":
                pass
        for node_name, node in self._nodes_pool.items():
            if not node.edge:  # Checks if edge is empty
                raise RuntimeError(f"Node '{node_name}' has an empty edge.")
        self._freeze = True

        return GraphRunner(graph_name=self.name,
                           graph_description=self.description,
                           nodes_pool=self._nodes_pool,
                           graph_type=self.state,
                           traced=self.traced,
                           trace_sinks=self.trace_sinks,
                           trace_limit=self.trace_limit)

    def detect_loop(self):
        """Detects loops in the graph.

        Returns:
            bool: True if a loop is detected, False otherwise.
        """
        start_pool = self._nodes_pool['START']
        visited_path = set()
        return self._walk_graph(start_pool, visited_path)

    def _walk_graph(self, current_node_item: NodePoolItem, path: set) -> bool:
        """Recursively walks the graph to detect loops.

        Handles all edge types: a `ForwardEdge` has a single successor, while
        `ConditionalEdge`/`ParallelEdge` have no static `to_node` (it's either
        resolved at runtime or fanned out to multiple branches), so every
        possible branch is explored.

        Args:
            current_node_item (NodePoolItem): The current node to visit.
            path (set): A set of visited node names in the current path.

        Returns:
            bool: True if a loop is detected, False otherwise.
        """
        current_node = current_node_item.node
        current_node_name = current_node.name
        if isinstance(current_node, _EndNode):
            return False

        # If the current node is already in the path, a loop is found.
        if current_node_name in path:
            return True  # Loop found

        path.add(current_node_name)

        edge = current_node_item.edge
        next_node_items = []
        if isinstance(edge, ForwardEdge):
            next_node_items = [edge.to_node]
        elif isinstance(edge, ConditionalEdge):
            next_node_items = [
                self._nodes_pool[target_name]
                for target_name in edge.condition.values()
                if target_name in self._nodes_pool
            ]
        elif isinstance(edge, ParallelEdge):
            next_node_items = list(edge.to_nodes)

        for next_node_item in next_node_items:
            if self._walk_graph(next_node_item, path):
                return True

        path.remove(current_node_name)
        return False
    
    def can_reach_node(self, start_node_name: str, target_node_name: str) -> bool:
        """Determines if the target node is reachable from the start node.

        Args:
            start_node_name (str): The name of the starting node.
            target_node_name (str): The name of the target node.

        Returns:
            bool: True if the target node is reachable, False otherwise.

        Raises:
            ValueError: If start_node_name or target_node_name do not exist.
        """
        if start_node_name not in self._nodes_pool:
            raise ValueError(f"Start node '{start_node_name}' does not exist.")
        if target_node_name not in self._nodes_pool:
            raise ValueError(f"Target node '{target_node_name}' does not exist.")

        visited = set()
        start_node_item = self._nodes_pool[start_node_name]
        return self._dfs_can_reach(start_node_item, target_node_name, visited)

    def _dfs_can_reach(self, current_node_item: NodePoolItem, target_node_name: str, visited: set) -> bool:
        """Helper method for DFS to check if target node is reachable.

        Args:
            current_node_item (NodePoolItem): The current node being visited.
            target_node_name (str): The name of the target node.
            visited (set): A set of names of visited nodes to prevent cycles.

        Returns:
            bool: True if the target node is reachable, False otherwise.
        """
        current_node_name = current_node_item.node.name

        if current_node_name == target_node_name:
            return True

        if current_node_name in visited:
            return False

        visited.add(current_node_name)

        edge = current_node_item.edge
        if edge is None:
            return False

        if isinstance(edge, ForwardEdge):
            next_node_item = edge.to_node
            if next_node_item and self._dfs_can_reach(next_node_item, target_node_name, visited):
                return True
        elif isinstance(edge, ConditionalEdge):
            for next_node_name_from_condition in edge.condition.values():
                # Conditional edges can point to node names as strings
                if next_node_name_from_condition in self._nodes_pool:
                    next_node_item = self._nodes_pool[next_node_name_from_condition]
                    if self._dfs_can_reach(next_node_item, target_node_name, visited):
                        return True
        elif isinstance(edge, ParallelEdge):
            for next_node_item in edge.to_nodes:
                if self._dfs_can_reach(next_node_item, target_node_name, visited):
                    return True
        return False
