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
import dataclasses
import heapq
import json
import logging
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


# --- Size limits --------------------------------------------------------------

# Bytes per recorded value: a bigger value is recorded as a marker. The state
# the nodes see and what `run()` returns are never changed.
DEFAULT_TRACE_LIMIT = 256 * 1024
_PREVIEW_CHARS = 200

logger = logging.getLogger("orkes")


def _json_size(value, budget: float = float("inf")) -> int:
    """About how many bytes `value` takes in a trace file, as `to_json`
    writes it. Stops counting once past `budget`, so checking a huge value
    against a limit costs about as much as the limit, not the value."""
    t = type(value)
    if t is str:
        if value.isascii() or len(value) > budget:
            return len(value) + 2
        return len(json.dumps(value))       # non-ASCII is written as \uXXXX escapes
    if value is None or t is bool or t is int or t is float:
        return len(repr(value))
    if t is dict or isinstance(value, dict):
        total = 2
        for key, item in value.items():
            total += (len(key) if type(key) is str else len(str(key))) + 4
            total += _json_size(item, budget - total)
            if total > budget:
                break
        return total
    if t is list or t is tuple or isinstance(value, (list, tuple)):
        total = 2
        for item in value:
            total += _json_size(item, budget - total) + 1
            if total > budget:
                break
        return total
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        total = 2
        for field in dataclasses.fields(value):
            total += len(field.name) + 4 + _json_size(getattr(value, field.name), budget - total)
            if total > budget:
                break
        return total
    if isinstance(value, (bytes, bytearray)):
        return len(value) + 5
    return _json_size(str(value), budget)


def _marker(value, size: int) -> Dict:
    """What's recorded instead of a value over the limit."""
    marker: Dict[str, Any] = {"_truncated": True, "size": size, "type": type(value).__name__}
    if isinstance(value, str):
        marker["preview"] = value[:_PREVIEW_CHARS]
    elif hasattr(value, "__len__"):
        try:
            marker["length"] = len(value)
        except Exception:
            pass
    return marker


def is_truncated(value) -> bool:
    """Whether a recorded value is a marker for a value over `trace_limit`."""
    return type(value) is dict and value.get("_truncated") is True


class _Limiter:
    """Applies a run's `trace_limit` to what's recorded, and warns once per
    run for each place a value was over it."""

    def __init__(self, limit: Optional[int]):
        self.limit = limit
        self._warned = set()

    def value(self, value, where: str, copy_value: bool = False, warn_as=None):
        """`value`, or what's recorded instead if it's over the limit: for a
        dict, the same dict with its too-big fields replaced (so `role` or
        `id` stay readable), otherwise a marker. With `copy_value`, a value
        under the limit is returned as a copy."""
        if self.limit is not None and _json_size(value, self.limit) > self.limit:
            if type(value) is dict:
                fields = {key: self.value(item, where, warn_as=warn_as or where) for key, item in value.items()}
                if _json_size(fields, self.limit) <= self.limit:
                    return fields
            size = _json_size(value)
            self._warn(warn_as or where, where, size)
            return _marker(value, size)
        return _copy(value) if copy_value else value

    def _warn(self, key, where: str, size: int) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        logger.warning(
            "Trace: %s is %s, over trace_limit (%s); the trace records a truncated "
            "marker instead. The value itself is unchanged. Values over the limit "
            "here are truncated without another warning for the rest of this run.",
            where, _human(size), _human(self.limit))

    def state_value(self, value, key: str, where: str):
        """A state value: a list is limited item by item, so its length and
        later appends to it stay right."""
        where = f"{where} state key {key!r}".strip()
        if self.limit is not None and type(value) is list:
            limited = None
            for i, item in enumerate(value):
                recorded = self.value(item, f"an item of {where}", warn_as=key)
                if recorded is not item:
                    if limited is None:
                        limited = list(value)
                    limited[i] = recorded
            return value if limited is None else limited
        return self.value(value, where, warn_as=key)

    def state(self, state: Optional[Dict], where: str) -> Optional[Dict]:
        if self.limit is None or not state:
            return state
        return {key: self.state_value(value, key, where) for key, value in state.items()}

    def update(self, update: Dict, where: str) -> Dict:
        """A `state_update` with values over the limit replaced. Builds new
        dicts and lists, so the reference the update came from is unchanged."""
        if self.limit is None or not update:
            return update
        limited = dict(update)
        if "set" in update:
            limited["set"] = {key: self.state_value(value, key, where) for key, value in update["set"].items()}
        if "append" in update:
            limited["append"] = {key: self.state_value(tail, key, where) for key, tail in update["append"].items()}
        return limited


def _human(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} bytes"


# --- LLM calls ----------------------------------------------------------------

TRACE_MESSAGES_MODES = ("new", "full", "none")

# How many earlier calls a call's messages are matched against. More than
# one, so a run that alternates two conversations (an agent and a router,
# say) still records each one compactly.
_MATCH_WINDOW = 8


def check_trace_messages(mode: str) -> str:
    """Validates a `trace_messages` value."""
    if mode not in TRACE_MESSAGES_MODES:
        raise ValueError(f"trace_messages must be one of {TRACE_MESSAGES_MODES}, got {mode!r}")
    return mode


class _MessageLog:
    """Numbers a run's LLM calls and records what each one was sent.

    `"full"` records a copy of every message; `"new"` records only the
    messages added since an earlier call whose messages this call's start
    with (`from_call`, `keep`); `"none"` records only the count. Tools equal
    to the previous call's are recorded as `{"same_as_call": n}`. Safe to use
    from several threads (a node making calls in parallel).
    """

    def __init__(self):
        import threading  # imported here: only traced runs build one

        self._lock = threading.Lock()
        self._count = 0
        # (call number, messages as recorded, in full) for recent calls with content.
        self._recent: List[Tuple[int, List]] = []
        self._last_tools: Optional[Tuple[int, Any]] = None

    def record(self, messages: List[Dict], tools: Optional[List], mode: str) -> Tuple[int, Dict, Any]:
        """Returns `(call_number, messages_record, tools_record)`.
        `messages` are plain dicts; only what's recorded is copied."""
        with self._lock:
            self._count += 1
            number = self._count
            tools_record = self._tools_record(number, tools)
            if mode == "none":
                return number, {"count": len(messages)}, tools_record
            if mode == "new":
                base = self._longest_prefix(messages)
                if base is not None:
                    base_number, base_messages = base
                    keep = len(base_messages)
                    new = _copy(messages[keep:])
                    self._remember(number, base_messages + new)
                    return number, {"messages": new, "from_call": base_number, "keep": keep}, tools_record
            recorded = _copy(list(messages))
            self._remember(number, recorded)
            return number, {"messages": recorded}, tools_record

    def _longest_prefix(self, messages: List) -> Optional[Tuple[int, List]]:
        best = None
        for number, earlier in reversed(self._recent):
            if (earlier and len(earlier) <= len(messages)
                    and (best is None or len(earlier) > len(best[1]))
                    and _same(messages[:len(earlier)], earlier)):
                best = (number, earlier)
        return best

    def _remember(self, number: int, recorded: List) -> None:
        self._recent.append((number, recorded))
        del self._recent[:-_MATCH_WINDOW]

    def _tools_record(self, number: int, tools: Optional[List]):
        if tools is None:
            return None
        if self._last_tools is not None and _same(self._last_tools[1], tools):
            return {"same_as_call": self._last_tools[0]}
        tools = _copy(tools)
        self._last_tools = (number, tools)
        return tools


class _CallReplay:
    """Rebuilds what each LLM call was sent, given the calls in order."""

    def __init__(self):
        self.messages: Dict[int, Optional[List]] = {}
        self.tools: Dict[int, Any] = {}

    def add(self, llm_trace) -> Tuple[Optional[List], Any]:
        """Returns `(messages, tools)` for this call: the full lists, or None
        where they weren't recorded (`trace_messages="none"`, or an earlier
        call that isn't available)."""
        number = _get(llm_trace, "call_number")
        record = _get(llm_trace, "messages")
        messages = None
        if isinstance(record, dict) and "messages" in record:
            new = list(record["messages"] or [])
            if "from_call" in record:
                base = self.messages.get(record["from_call"])
                messages = None if base is None else base[:record.get("keep", 0)] + new
            else:
                messages = new
        elif isinstance(record, list):
            messages = list(record)
        tools = _get(llm_trace, "tools")
        if isinstance(tools, dict) and "same_as_call" in tools:
            tools = self.tools.get(tools["same_as_call"])
        if number is not None:
            self.messages[number] = messages
            self.tools[number] = tools
        return messages, tools


def _llm_calls(trace) -> List:
    calls = [call for edge in (_get(trace, "edges_trace") or []) for call in (_get(edge, "llm_traces") or [])]
    return sorted(calls, key=lambda c: _get(c, "call_number") or 0)


def llm_messages_at(trace, call_number: int) -> Optional[List[Dict]]:
    """The messages LLM call `call_number` of this run was sent, in full.

    Rebuilds calls recorded with `trace_messages="new"` from the earlier
    calls they extend. Works on a `TracesSchema` or a trace loaded from its
    JSON file.

    Returns:
        A new list of message dicts, or None if the call was recorded with
        `trace_messages="none"`.

    Raises:
        KeyError: If the run has no call with that number.
    """
    replay = _CallReplay()
    for call in _llm_calls(trace):
        messages, _ = replay.add(call)
        if _get(call, "call_number") == call_number:
            return None if messages is None else copy.deepcopy(messages)
    raise KeyError(f"no LLM call number {call_number} in this trace")
