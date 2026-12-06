"""trace_limit: values over it are recorded as markers; the state the nodes
see and what run() returns are never changed."""
import json
import logging
from typing import Any, Dict, List, TypedDict
from unittest import mock

import pytest

from orkes.graph import OrkesGraph, is_truncated, llm_messages_at, orkes_tracable, state_at
from orkes.graph.trace_state import DEFAULT_TRACE_LIMIT, _json_size
from orkes.pilot import pause
from orkes.services.connectors import LLMFactory
from orkes.shared.schema import OrkesMessageSchema, OrkesMessagesSchema, to_json

BIG = "x" * 300_000           # over the 256 KB default
LIMIT = 10_000


class S(TypedDict):
    blob: Any
    items: List[Any]
    n: int


def graph(*nodes, **kw):
    """A linear graph of the given node functions."""
    g = OrkesGraph(S, **kw)
    names = []
    for i, fn in enumerate(nodes):
        name = f"{fn.__name__}{i}"
        g.add_node(name, fn)
        names.append(name)
    g.add_edge(g.START, names[0])
    for a, b in zip(names, names[1:]):
        g.add_edge(a, b)
    g.add_edge(names[-1], g.END)
    return g.compile()


def put_big(s):
    s["blob"] = BIG
    return s


def updates(runner):
    return [e.state_update for e in sorted(runner.trace.edges_trace, key=lambda e: e.edge_run_number)]


def test_default_limit_truncates_a_big_value_in_the_trace_only():
    runner = graph(put_big)
    result = runner.run({"blob": None, "items": [], "n": 0})

    assert result["blob"] == BIG                                   # the run is untouched
    recorded = updates(runner)[1]["set"]["blob"]
    assert is_truncated(recorded)
    assert recorded["type"] == "str"
    assert recorded["preview"] == "x" * 200
    assert abs(recorded["size"] - len(json.dumps(BIG))) < 10
    assert len(to_json(runner.trace)) < 20_000
    assert is_truncated(runner.trace.final_state["blob"])


def test_none_records_everything():
    runner = graph(put_big, trace_limit=None)
    runner.run({"blob": None, "items": [], "n": 0})
    assert updates(runner)[1]["set"]["blob"] == BIG


def test_values_under_the_limit_are_recorded_as_they_are():
    def small(s):
        s["blob"] = {"a": [1, 2, 3], "b": "y" * 5000}
        s["items"].append("z" * 5000)
        return s

    runner = graph(small, trace_limit=LIMIT)
    runner.run({"blob": None, "items": [], "n": 0})
    assert updates(runner)[1] == {"set": {"blob": {"a": [1, 2, 3], "b": "y" * 5000}},
                                  "append": {"items": ["z" * 5000]}}


def test_a_list_is_limited_item_by_item():
    def grow(s):
        s["items"].extend(["small", "y" * 20_000, {"k": "v"}])
        return s

    def grow_more(s):
        s["items"].append("after")
        return s

    runner = graph(grow, grow_more, trace_limit=LIMIT)
    runner.run({"blob": None, "items": ["first"], "n": 0})

    tail = updates(runner)[1]["append"]["items"]
    assert tail[0] == "small" and tail[2] == {"k": "v"}
    assert is_truncated(tail[1]) and tail[1]["size"] > 20_000
    assert updates(runner)[2] == {"append": {"items": ["after"]}}  # diffs stay right after truncation

    replayed = state_at(runner.trace, len(runner.trace.edges_trace))["items"]
    assert len(replayed) == 5
    assert replayed[0] == "first" and replayed[-1] == "after" and is_truncated(replayed[2])


def test_a_list_set_whole_keeps_its_length():
    def docs(s):
        s["items"] = [{"id": i, "text": "d" * (20_000 if i == 3 else 100)} for i in range(5)]
        return s

    runner = graph(docs, trace_limit=LIMIT)
    runner.run({"blob": None, "items": ["old"], "n": 0})
    recorded = updates(runner)[1]["set"]["items"]
    assert [is_truncated(d["text"]) for d in recorded] == [False, False, False, True, False]
    assert recorded[3]["id"] == 3                                  # a dict keeps its small fields


def test_a_dict_of_many_medium_fields_is_truncated_whole():
    def fill(s):
        s["blob"] = {f"k{i}": "m" * 2_000 for i in range(20)}       # 40 KB, each field under the limit
        return s

    runner = graph(fill, trace_limit=LIMIT)
    runner.run({"blob": None, "items": [], "n": 0})
    recorded = updates(runner)[1]["set"]["blob"]
    assert is_truncated(recorded) and recorded["type"] == "dict" and recorded["length"] == 20


def test_later_changes_to_a_truncated_value_are_still_seen():
    def same(s):
        return s

    def shrink(s):
        s["blob"] = "small now"
        return s

    runner = graph(put_big, same, shrink, trace_limit=LIMIT)
    runner.run({"blob": None, "items": [], "n": 0})
    recorded = updates(runner)
    assert is_truncated(recorded[1]["set"]["blob"])
    assert recorded[2] == {}                                       # unchanged, not re-recorded
    assert recorded[3] == {"set": {"blob": "small now"}}
    assert runner.trace.final_state["blob"] == "small now"


def test_initial_state_is_limited():
    def step(s):
        s["n"] += 1
        return s

    runner = graph(step, trace_limit=LIMIT)
    result = runner.run({"blob": BIG, "items": ["a", BIG], "n": 0})
    assert result["blob"] == BIG
    assert is_truncated(runner.trace.initial_state["blob"])
    assert runner.trace.initial_state["items"][0] == "a"
    assert is_truncated(runner.trace.initial_state["items"][1])
    assert updates(runner)[1] == {"set": {"n": 1}}


def test_one_warning_per_run_per_place(caplog):
    class L(TypedDict):
        blob: Any
        n: int

    g = OrkesGraph(L, trace_limit=LIMIT)

    def loop(s):
        s["blob"] = BIG + str(s["n"])
        s["n"] += 1
        return s

    g.add_node("loop", loop)
    g.add_edge(g.START, "loop")
    g.add_conditional_edge("loop", lambda s: "more" if s["n"] < 5 else "done", {"more": "loop", "done": "END"})
    runner = g.compile()

    with caplog.at_level(logging.WARNING, logger="orkes"):
        runner.run({"blob": None, "n": 0})
    warnings = [r.getMessage() for r in caplog.records if "trace_limit" in r.getMessage()]
    assert len(warnings) == 1                                      # not again for the final state either
    assert "'blob'" in warnings[0] and "unchanged" in warnings[0]
    truncated = [e.state_update["set"]["blob"] for e in runner.trace.edges_trace if "blob" in e.state_update.get("set", {})]
    assert len(truncated) == 5 and all(map(is_truncated, truncated))

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="orkes"):
        runner.run({"blob": None, "n": 0})
    assert any("after node 'loop'" in r.getMessage() for r in caplog.records)   # a new run warns again


def test_runner_setting_is_used_by_the_next_run():
    runner = graph(put_big)
    runner.trace_limit = None
    runner.run({"blob": None, "items": [], "n": 0})
    assert updates(runner)[1]["set"]["blob"] == BIG


def test_edits_while_paused_are_limited():
    def stop_here(s):
        pause("look")
        return s

    def step(s):
        s["n"] += 1
        return s

    runner = graph(stop_here, step, trace_limit=LIMIT)
    runner.run({"blob": None, "items": [], "n": 0})
    runner.graph_state["blob"] = BIG
    result = runner.resume()
    assert result["blob"] == BIG
    assert is_truncated(runner.trace.pauses[0]["state_edit"]["set"]["blob"])


# --- LLM calls and traced functions ----------------------------------------------

def _post(url, headers=None, json=None, timeout=None):
    response = mock.Mock()
    response.raise_for_status = lambda: None
    response.json = lambda: {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
    return response


def test_a_huge_message_is_truncated_and_later_calls_stay_compact():
    client = LLMFactory.create_openai(api_key="k")
    convo = OrkesMessagesSchema(messages=[])

    def call(content):
        def node(s):
            convo.messages.append(OrkesMessageSchema(role="user", content=content))
            client.send_message(convo)
            return s
        return node

    runner = graph(call("short"), call("y" * 50_000), call("again"), trace_limit=LIMIT)
    with mock.patch("orkes.services.connectors.requests.post", side_effect=_post):
        runner.run({"blob": None, "items": [], "n": 0})

    calls = sorted((c for e in runner.trace.edges_trace for c in e.llm_traces), key=lambda c: c.call_number)
    big = calls[1].messages["messages"][-1]
    assert big["role"] == "user" and is_truncated(big["content"])
    assert calls[2].messages["from_call"] == 2                     # matching uses the real messages
    third = llm_messages_at(runner.trace, 3)
    assert [m["content"] if not is_truncated(m["content"]) else "<cut>" for m in third] == ["short", "<cut>", "again"]
    assert convo.messages[1].content == "y" * 50_000


def test_traced_function_arguments_and_result_are_limited():
    @orkes_tracable
    def read_file(path, data):
        return data * 2

    def node(s):
        s["n"] = len(read_file("a.txt", data="y" * 8_000))
        return s

    runner = graph(node, trace_limit=LIMIT)
    runner.run({"blob": None, "items": [], "n": 0})
    [record] = [f for e in runner.trace.edges_trace for f in e.function_traces]
    assert record.input_args == ("a.txt",)
    assert record.input_kwargs == {"data": "y" * 8_000}
    assert is_truncated(record.return_value) and record.return_value["size"] > 16_000
    assert runner.graph_state["n"] == 16_000


# --- Measuring --------------------------------------------------------------------

@pytest.mark.parametrize("value", [
    "plain", "ünïcode ✓", 12345, 3.25, None, True, ["a", 1, {"b": [2, 3]}], {"k": {"n": [1, 2], "s": "t" * 100}},
    [{"role": "user", "content": "c" * 1000}] * 20,
])
def test_size_is_close_to_the_json_size(value):
    exact = len(json.dumps(value).encode())
    assert abs(_json_size(value) - exact) <= max(4, exact * 0.1)


def test_size_stops_counting_past_the_budget():
    huge = ["a" * 1000] * 100_000
    assert 10_000 < _json_size(huge, 10_000) < 12_000


def test_default_is_256_kb():
    assert DEFAULT_TRACE_LIMIT == 256 * 1024
