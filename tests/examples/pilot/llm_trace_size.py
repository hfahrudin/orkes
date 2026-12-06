"""LLM call records: a copy of what each call was sent, and only as much of it
as you ask for.

One conversation grows by a user message and a reply every turn, and is sent
to the LLM each turn (the HTTP call is mocked, so this runs offline).

1. Each call's record shows what that call was sent, not the conversation as
   it is at the end of the run.
2. The same 400-call run with trace_messages="new", "full" and "none":
   size of the LLM call records.
3. llm_messages_at() rebuilds what any call was sent.
"""
import time
from typing import Any, TypedDict
from unittest import mock

from orkes.graph import OrkesGraph, llm_messages_at
from orkes.services.connectors import LLMFactory
from orkes.shared.schema import OrkesMessageSchema, OrkesMessagesSchema, to_json


class Chat(TypedDict):
    turns: int
    goal: int


def fake_post(url, headers=None, json=None, timeout=None):
    response = mock.Mock()
    response.raise_for_status = lambda: None
    response.json = lambda: {"choices": [{"message": {"role": "assistant", "content": "ok " + "r" * 500}}]}
    return response


def run(turns, mode):
    client = LLMFactory.create_openai(api_key="demo", trace_messages=mode)
    conversation = OrkesMessagesSchema(messages=[])       # kept outside the state on purpose

    def turn(state: Chat):
        conversation.messages.append(OrkesMessageSchema(role="user", content=f"turn {state['turns']} " + "x" * 2000))
        reply = client.send_message(conversation)
        conversation.messages.append(OrkesMessageSchema(role="assistant", content=reply["content"]["content"]))
        state["turns"] += 1
        return state

    graph = OrkesGraph(Chat, name=f"llm_trace_{mode}")
    graph.add_node("turn", turn)
    graph.add_edge(graph.START, "turn")
    graph.add_conditional_edge("turn", lambda s: "more" if s["turns"] < s["goal"] else "done",
                               {"more": "turn", "done": "END"}, max_passes=10_000)
    runner = graph.compile()
    start = time.perf_counter()
    with mock.patch("orkes.services.connectors.requests.post", side_effect=fake_post):
        runner.run({"turns": 0, "goal": turns})
    took = time.perf_counter() - start
    calls = [c for e in runner.trace.edges_trace for c in e.llm_traces]
    size = sum(len(to_json(c).encode()) for c in calls)
    return runner, calls, size, took


if __name__ == "__main__":
    print("== 1. each call records what it was sent")
    runner, calls, _, _ = run(5, "new")
    for call in calls:
        sent = llm_messages_at(runner.trace, call.call_number)
        recorded = call.messages
        how = (f"from call {recorded['from_call']}, keep {recorded['keep']}, + {len(recorded['messages'])} new"
               if "from_call" in recorded else f"{len(recorded['messages'])} message(s), in full")
        print(f"  call {call.call_number}: was sent {len(sent)} message(s); recorded as {how}")

    print("\n== 2. 400 calls on one growing conversation")
    for mode in ("new", "full", "none"):
        _, calls, size, took = run(400, mode)
        print(f"  trace_messages={mode!r:7s} LLM call records {size / 1e6:7.2f} MB   run {took * 1000:5.0f} ms")

    print("\n== 3. llm_messages_at rebuilds a call")
    runner, calls, _, _ = run(400, "new")
    last = llm_messages_at(runner.trace, 400)
    print(f"  call 400 was sent {len(last)} messages; first: {last[0]['content'][:12]!r}..., "
          f"last: {last[-1]['content'][:12]!r}...")
