"""LLM calls and @orkes_tracable functions in traces: records are copies of
what was sent, and `trace_messages` controls how much of each call's
messages is kept."""
import asyncio
import contextvars
import json
import threading
from typing import Any, List, TypedDict
from unittest import mock

import pytest

from orkes.graph import OrkesGraph, llm_messages_at, orkes_tracable
from orkes.services.connectors import LLMConfig, LLMFactory
from orkes.shared.schema import OrkesMessageSchema, OrkesMessagesSchema, to_json


class State(TypedDict):
    convo: Any
    turns: int
    goal: int


def fake_post():
    """A mocked requests.post that records the messages each call sent."""
    sent = []

    def post(url, headers=None, json=None, timeout=None):
        sent.append([m["content"] for m in json["messages"]])
        response = mock.Mock()
        response.raise_for_status = lambda: None
        response.json = lambda: {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        return response

    return post, sent


def chat_loop(client, per_call=None, router=None):
    """One node, looping: appends a user message to one shared conversation
    and calls the LLM. With `router`, a second short conversation is called
    in between, every turn."""
    graph = OrkesGraph(State)

    def turn(state):
        state["convo"].messages.append(OrkesMessageSchema(role="user", content=f"turn {state['turns']} " + "x" * 500))
        kwargs = {} if per_call is None else {"trace_messages": per_call(state["turns"])}
        client.send_message(state["convo"], **kwargs)
        if router is not None:
            router.send_message(OrkesMessagesSchema(messages=[{"role": "user", "content": "route?"}]))
        state["convo"].messages.append(OrkesMessageSchema(role="assistant", content="ok"))
        state["turns"] += 1
        return state

    graph.add_node("turn", turn)
    graph.add_edge(graph.START, "turn")
    graph.add_conditional_edge("turn", lambda s: "more" if s["turns"] < s["goal"] else "done",
                               {"more": "turn", "done": "END"}, max_passes=10_000)
    return graph.compile()


def run_chat(app, goal):
    post, sent = fake_post()
    with mock.patch("orkes.services.connectors.requests.post", side_effect=post):
        app.run({"convo": OrkesMessagesSchema(messages=[]), "turns": 0, "goal": goal})
    return sent


def calls(trace):
    return sorted((c for e in trace.edges_trace for c in e.llm_traces), key=lambda c: c.call_number)


# --- What was sent ------------------------------------------------------------

@pytest.mark.parametrize("mode", ["new", "full"])
def test_each_call_records_what_it_was_sent_not_the_conversation_later(mode):
    app = chat_loop(LLMFactory.create_openai(api_key="k", trace_messages=mode))
    sent = run_chat(app, 5)

    records = calls(app.trace)
    assert [c.call_number for c in records] == [1, 2, 3, 4, 5]
    for call, contents in zip(records, sent):
        rebuilt = llm_messages_at(app.trace, call.call_number)
        assert [m["content"] for m in rebuilt] == contents
    # The bug: the first call's record used to show the whole final conversation.
    assert len(llm_messages_at(app.trace, 1)) == 1


def test_new_records_only_added_messages():
    app = chat_loop(LLMFactory.create_openai(api_key="k"))
    run_chat(app, 4)
    records = calls(app.trace)
    assert set(records[0].messages) == {"messages"}                  # nothing earlier to extend
    for earlier, call in zip(records, records[1:]):
        assert call.messages["from_call"] == earlier.call_number
        assert call.messages["keep"] == 2 * earlier.call_number - 1
        assert len(call.messages["messages"]) == 2                    # last reply + new user message


def test_full_records_every_message():
    app = chat_loop(LLMFactory.create_openai(api_key="k", trace_messages="full"))
    run_chat(app, 3)
    assert [len(c.messages["messages"]) for c in calls(app.trace)] == [1, 3, 5]


def test_none_records_only_the_count():
    app = chat_loop(LLMFactory.create_openai(api_key="k", trace_messages="none"))
    run_chat(app, 3)
    records = calls(app.trace)
    assert [c.messages for c in records] == [{"count": 1}, {"count": 3}, {"count": 5}]
    # Only the LLM call records: this conversation also lives in the state,
    # which the trace records as usual.
    assert all("x" * 500 not in to_json(c) for c in records)
    assert llm_messages_at(app.trace, 2) is None


def test_a_per_call_override_does_not_break_the_chain():
    client = LLMFactory.create_openai(api_key="k")
    app = chat_loop(client, per_call=lambda turn: {1: "none", 2: "full"}.get(turn, "new"))
    sent = run_chat(app, 5)

    records = calls(app.trace)
    assert records[1].messages == {"count": 3}
    assert "from_call" not in records[2].messages
    assert records[3].messages["from_call"] == 3                     # extends the full call, not the none one
    for call, contents in zip(records, sent):
        rebuilt = llm_messages_at(app.trace, call.call_number)
        if call.call_number != 2:
            assert [m["content"] for m in rebuilt] == contents


def test_interleaved_conversations_each_stay_compact():
    client = LLMFactory.create_openai(api_key="k")
    app = chat_loop(client, router=client)
    sent = run_chat(app, 6)

    records = calls(app.trace)
    agent = records[0::2]
    assert all(len(c.messages["messages"]) == 2 for c in agent[1:])
    for call, contents in zip(records, sent):
        assert [m["content"] for m in llm_messages_at(app.trace, call.call_number)] == contents


def test_a_rewritten_conversation_is_recorded_in_full_once():
    client = LLMFactory.create_openai(api_key="k")
    graph = OrkesGraph(State)

    def turn(state):
        convo = state["convo"].messages
        convo.append(OrkesMessageSchema(role="user", content=f"turn {state['turns']}"))
        if state["turns"] == 3:
            convo[:] = [OrkesMessageSchema(role="user", content="summary")] + convo[-1:]   # compaction
        client.send_message(state["convo"])
        state["turns"] += 1
        return state

    graph.add_node("turn", turn)
    graph.add_edge(graph.START, "turn")
    graph.add_conditional_edge("turn", lambda s: "more" if s["turns"] < 6 else "done",
                               {"more": "turn", "done": "END"})
    app = graph.compile()
    sent = run_chat(app, 6)

    records = calls(app.trace)
    assert "from_call" not in records[3].messages                    # after compaction: whole
    assert records[4].messages["from_call"] == 4                     # then compact again
    for call, contents in zip(records, sent):
        assert [m["content"] for m in llm_messages_at(app.trace, call.call_number)] == contents


def test_unchanged_tools_refer_to_the_call_that_recorded_them():
    def get_weather(city: str) -> str:
        """Get the weather for a city."""
        return "sunny"

    client = LLMFactory.create_openai(api_key="k")
    graph = OrkesGraph(State)

    def turn(state):
        client.send_message(OrkesMessagesSchema(messages=[{"role": "user", "content": "hi"}]), tools=[get_weather])
        state["turns"] += 1
        return state

    graph.add_node("turn", turn)
    graph.add_edge(graph.START, "turn")
    graph.add_conditional_edge("turn", lambda s: "more" if s["turns"] < 3 else "done",
                               {"more": "turn", "done": "END"})
    app = graph.compile()
    run_chat(app, 3)
    records = calls(app.trace)
    assert records[0].tools[0]["name"] == "get_weather"
    assert records[1].tools == {"same_as_call": 1}
    assert records[2].tools == {"same_as_call": 1}


def test_llm_messages_at_works_on_a_saved_trace():
    app = chat_loop(LLMFactory.create_openai(api_key="k"))
    sent = run_chat(app, 4)
    saved = json.loads(to_json(app.trace))
    assert [m["content"] for m in llm_messages_at(saved, 4)] == sent[3]
    with pytest.raises(KeyError):
        llm_messages_at(saved, 9)


def test_calls_from_several_threads_in_one_node():
    client = LLMFactory.create_openai(api_key="k")
    graph = OrkesGraph(State)

    def fan_out(state):
        def ask(i):
            client.send_message(OrkesMessagesSchema(messages=[{"role": "user", "content": f"q{i}"}]))
        # Threads don't inherit the run's context; copy it like a real node would.
        threads = [threading.Thread(target=contextvars.copy_context().run, args=(ask, i)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return state

    graph.add_node("fan_out", fan_out)
    graph.add_edge(graph.START, "fan_out")
    graph.add_edge("fan_out", graph.END)
    app = graph.compile()
    run_chat(app, 1)
    records = calls(app.trace)
    assert [c.call_number for c in records] == list(range(1, 21))
    contents = sorted(llm_messages_at(app.trace, c.call_number)[0]["content"] for c in records)
    assert contents == sorted(f"q{i}" for i in range(20))


def test_invalid_trace_messages_is_refused():
    with pytest.raises(ValueError, match="trace_messages"):
        LLMConfig(api_key="k", base_url="u", model="m", trace_messages="some")
    with pytest.raises(ValueError, match="trace_messages"):
        LLMFactory.create_anthropic(api_key="k", trace_messages="all")


def test_trace_messages_is_not_sent_to_the_provider():
    post, _ = fake_post()
    seen = {}

    def spy(url, headers=None, json=None, timeout=None):
        seen.update(json)
        return post(url, headers, json, timeout)

    app = chat_loop(LLMFactory.create_openai(api_key="k"), per_call=lambda turn: "full")
    with mock.patch("orkes.services.connectors.requests.post", side_effect=spy):
        app.run({"convo": OrkesMessagesSchema(messages=[]), "turns": 0, "goal": 1})
    assert "trace_messages" not in seen


def test_a_long_conversation_stays_small():
    """400 calls on one growing conversation: a full copy per call was ~10x
    this size at 100 calls and grows with the square of the calls."""
    app = chat_loop(LLMFactory.create_openai(api_key="k"))
    run_chat(app, 400)
    llm_bytes = sum(len(to_json(c).encode()) for c in calls(app.trace))
    assert llm_bytes < 2 * 1024 * 1024
    assert len(llm_messages_at(app.trace, 400)) == 799


# --- Streaming ---------------------------------------------------------------

def test_streamed_calls_are_recorded_the_same_way():
    client = LLMFactory.create_openai(api_key="k")

    class FakeResponse:
        def raise_for_status(self):
            pass

        @property
        def content(self):
            async def lines():
                yield b'data: {"choices": [{"delta": {"content": "Hel"}}]}\n'
                yield b'data: {"choices": [{"delta": {"content": "lo"}}]}\n'
            return lines()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        def post(self, *args, **kwargs):
            return FakeResponse()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    graph = OrkesGraph(State)

    async def turn(state):
        state["convo"].messages.append(OrkesMessageSchema(role="user", content=f"turn {state['turns']}"))
        async for _ in client.stream_message(state["convo"]):
            pass
        state["convo"].messages.append(OrkesMessageSchema(role="assistant", content="Hello"))
        state["turns"] += 1
        return state

    graph.add_node("turn", turn)
    graph.add_edge(graph.START, "turn")
    graph.add_conditional_edge("turn", lambda s: "more" if s["turns"] < 3 else "done",
                               {"more": "turn", "done": "END"})
    app = graph.compile()
    with mock.patch("orkes.services.connectors.aiohttp.ClientSession", FakeSession):
        asyncio.run(app.arun({"convo": OrkesMessagesSchema(messages=[]), "turns": 0, "goal": 3}))

    records = calls(app.trace)
    assert [c.parsed_response.content for c in records] == ["Hello"] * 3
    assert records[2].messages["from_call"] == 2
    assert [m["content"] for m in llm_messages_at(app.trace, 3)] == ["turn 0", "Hello", "turn 1", "Hello", "turn 2"]


# --- @orkes_tracable ------------------------------------------------------------

class Box(TypedDict):
    items: List[int]


def test_traced_function_records_inputs_before_and_output_after():
    @orkes_tracable
    def grow(items):
        items.append(len(items))          # changes its own input
        return items

    graph = OrkesGraph(Box)

    def node(state):
        grow(state["items"])
        state["items"].append(99)         # changes the returned list later
        return state

    graph.add_node("node", node)
    graph.add_edge(graph.START, "node")
    graph.add_edge("node", graph.END)
    app = graph.compile()
    app.run({"items": [7]})

    [record] = app.trace.edges_trace[1].function_traces
    assert record.input_args == ([7],)
    assert record.return_value == [7, 1]
