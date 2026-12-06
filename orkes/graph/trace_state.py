"""State in traces: each step records only what it changed.

A run's trace stores the state once (`initial_state`), then each edge's
`state_update`: the keys its node added or replaced (`set`), items it added
to the end of a list (`append`), and keys it deleted (`remove`). `state_at()`
rebuilds the state before any edge by replaying those updates.

The runner computes an update by comparing the live state with a private
copy (the reference), so changes made in place (`state["x"].append(...)`)
are caught whatever the node returns.
"""
import copy
import heapq
import types
from typing import Any, Dict, List, Optional, Tuple

# Values deepcopy returns as the same object. Seeing the same object in the
# reference and the live state is expected for these, not a sign that the
# copy fell back to sharing.
_SHARED_BY_COPY = (
    str, bytes, int, float, complex, bool, type(None), tuple, frozenset, range,
    type, types.FunctionType, types.BuiltinFunctionType, types.ModuleType,
)


def _copy(value):
    """A deep copy, or the value itself if it can't be copied (e.g. it holds
    a lock or a client)."""
    try:
        return copy.deepcopy(value)
    except Exception:
        return value


def _copy_state(state: Dict) -> Dict:
    """A deep copy of a state dict, copying value by value if the whole
    can't be copied (values that can't be copied are shared)."""
    try:
        return copy.deepcopy(state)
    except Exception:
        return {key: _copy(value) for key, value in state.items()}


def _same(old, new) -> bool:
    """Whether `new` is known to equal `old`. False when unsure: a different
    type at the top level, `==` that raises or doesn't return a plain bool
    (numpy arrays), NaN, or one shared mutable object (a value that couldn't
    be copied, so in-place changes to it can't be seen)."""
    if type(old) is not type(new):
        return False
    if old is new and not isinstance(new, _SHARED_BY_COPY):
        return False
    try:
        return (old == new) is True
    except Exception:
        return False


def diff_state(reference: Dict, live: Dict) -> Dict:
    """Returns what changed from `reference` to `live`, and brings `reference`
    up to date.

    `reference` is the caller's private copy; its values are replaced, never
    changed in place, so values shared with a returned update stay as recorded.
    Only changed values are copied.
    """
    update: Dict[str, Any] = {}
    removed = [key for key in reference if key not in live]
    for key in removed:
        del reference[key]
    if removed:
        update["remove"] = removed
    for key, new in live.items():
        if key in reference:
            old = reference[key]
            if _same(old, new):
                continue
            if (type(old) is list and type(new) is list and len(new) > len(old)
                    and _same(new[:len(old)], old)):
                tail = _copy(new[len(old):])
                update.setdefault("append", {})[key] = tail
                reference[key] = old + tail
                continue
        value = _copy(new)
        update.setdefault("set", {})[key] = value
        reference[key] = value
    return update


def apply_update(state: Dict, update: Optional[Dict]) -> None:
    """Applies a `state_update` to `state`. Replaces values, never changes
    them in place, so the update's own values are left as recorded."""
    if not update:
        return
    for key in update.get("remove", ()):
        state.pop(key, None)
    state.update(update.get("set", {}))
    for key, tail in update.get("append", {}).items():
        state[key] = list(state.get(key, [])) + list(tail)


def _get(obj, name, default=None):
    """Reads a field from a trace object or from its JSON dict."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _parent(path: str) -> str:
    return path.rpartition("/")[0]


class _Replay:
    """Rebuilds state edge by edge, in the order the edges started.

    Edges may be fed in any order (a parallel edge is recorded after its
    branches); each is released once every edge that started before it has
    been seen. Branch edges (`meta["branch"]`) change their branch's own
    state, which starts from its parent's state at the fork.
    """

    def __init__(self, initial_state: Optional[Dict], pauses: Optional[List] = None):
        self.states: Dict[str, Dict] = {"": dict(initial_state or {})}
        self.pauses = pauses if pauses is not None else []
        self._applied_edits = 0
        self._next = 1
        self._waiting: List[Tuple[int, int, Any]] = []
        self._seq = 0

    def push(self, edge) -> List[Tuple[Any, Dict]]:
        """Feeds one edge; returns the edges now ready, in order, each with
        the state before it (a new dict; its values must not be changed)."""
        number = _get(edge, "edge_run_number") or 0
        heapq.heappush(self._waiting, (number, self._seq, edge))
        self._seq += 1
        ready = []
        while self._waiting and self._waiting[0][0] <= self._next:
            ready.append(self._step(heapq.heappop(self._waiting)[2]))
        return ready

    def drain(self) -> List[Tuple[Any, Dict]]:
        """Releases every waiting edge, in order, even with gaps."""
        ready = []
        while self._waiting:
            ready.append(self._step(heapq.heappop(self._waiting)[2]))
        return ready

    def finish(self) -> Dict:
        """The main state after every edge and every edit made while paused."""
        self.drain()
        self._apply_edits(float("inf"))
        return dict(self.states[""])

    def _apply_edits(self, before_number) -> None:
        """Applies edits made while paused that came before edge `before_number`."""
        while self._applied_edits < len(self.pauses):
            pause = self.pauses[self._applied_edits]
            if not _get(pause, "ignored"):
                after = _get(pause, "after_edge")
                if after is None:
                    # Requested but not taken effect yet (a live run): its
                    # position isn't known, so later edits wait for it.
                    return
                if after >= before_number:
                    return
                apply_update(self.states[""], _get(pause, "state_edit"))
            self._applied_edits += 1

    def _step(self, edge) -> Tuple[Any, Dict]:
        number = _get(edge, "edge_run_number") or 0
        self._next = max(self._next, number + 1)
        self._apply_edits(number)
        path = (_get(edge, "meta") or {}).get("branch", "")
        if path not in self.states:
            self.states[path] = dict(self.states.get(_parent(path), self.states[""]))
        state = self.states[path]
        before = dict(state)
        apply_update(state, _get(edge, "state_update"))
        if _get(edge, "edge_type") == "__parallel__":
            # A new fork from this path: its branches start fresh.
            prefix = f"{path}/" if path else ""
            for key in [k for k in self.states if k and k.startswith(prefix) and k != path]:
                del self.states[key]
        return edge, before


def state_at(trace, index: int) -> Dict:
    """The state just before `trace.edges_trace[index]` ran.

    For an edge inside a parallel branch, the branch's own state. With
    `index == len(trace.edges_trace)`, the state at the end of the run
    (equal to `final_state`). Works on a `TracesSchema` or on a trace loaded
    from its JSON file.

    Args:
        trace: The run's trace.
        index: Position of the edge in `edges_trace`.

    Returns:
        A new dict; changing it doesn't change the trace.

    Raises:
        IndexError: If `index` is out of range.
    """
    edges = _get(trace, "edges_trace") or []
    if not 0 <= index <= len(edges):
        raise IndexError(f"edge index {index} is out of range for a trace with {len(edges)} edges")
    replay = _Replay(_get(trace, "initial_state"), _get(trace, "pauses"))
    if index == len(edges):
        for edge in edges:
            replay.push(edge)
        return _copy_state(replay.finish())
    target = edges[index]
    for edge in edges:
        for ready, before in replay.push(edge):
            if ready is target:
                return _copy_state(before)
    for ready, before in replay.drain():
        if ready is target:
            return _copy_state(before)
    raise IndexError(f"edge {index} could not be replayed")
