import asyncio
import json
import logging
import sys
import time
import types

import pytest

USER = {"id": "u-1", "name": "Mia Muster", "email": "mia@example.com", "role": "user"}
MODEL = {
    "id": "support",
    "name": "Support",
    "owned_by": "openai",
    "info": {"base_model_id": "gpt-stub", "params": {}, "meta": {}},
}
USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 40,
    "total_tokens": 1040,
    "prompt_tokens_details": {"cached_tokens": 600},
    "completion_tokens_details": {"reasoning_tokens": 8},
}


class Chat:
    """Calls the hooks as Open WebUI does for one answer."""

    def __init__(self, function, mcpd, chat="c-1", message="m-1", content="Where is my order?", **valves):
        self.function = function
        self.filter = getattr(function, "shared", None) or function.Filter()
        function.shared = self.filter
        self.filter.valves = self.filter.Valves(endpoint=mcpd.url, **valves)
        self.metadata = {"chat_id": chat, "message_id": message, "session_id": "s-1", "user_id": "u-1"}
        self.messages = [{"role": "system", "content": "Be kind."}, {"role": "user", "content": content}]

    async def inlet(self):
        body = {"model": "support", "messages": list(self.messages), "metadata": self.metadata}
        assert await self.filter.inlet(body, USER, self.metadata, MODEL) is body

    async def request(self, *more, **fields):
        self.messages += more
        body = {"model": "support", "messages": list(self.messages), "stream": True, **fields}
        assert await self.filter.request(body, USER, self.metadata, MODEL) is body

    async def chunk(self, delta=None, finish=None, **more):
        choices = [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]
        event = {"id": "x", "model": "gpt-stub-2027", "choices": choices, **more}
        assert await self.filter.stream(event, self.metadata) is event

    async def say(self, text, finish="stop"):
        for word in text.split(" "):
            await self.chunk({"content": word + " "})
        await self.chunk({}, finish)
        await self.chunk(usage=USAGE)

    async def call(self, *tools):
        for index, (name, arguments) in enumerate(tools):
            function = {"name": name, "arguments": arguments[:3]}
            await self.chunk({"tool_calls": [{"index": index, "id": f"call-{index}", "function": function}]})
            rest = {"index": index, "function": {"arguments": arguments[3:]}}
            await self.chunk({"tool_calls": [rest]})
        await self.chunk({}, "tool_calls")
        await self.chunk(usage=USAGE)

    async def outlet(self, content, **more):
        answer = {"id": self.metadata["message_id"], "role": "assistant", "content": content, **more}
        messages = [*self.messages, answer]
        body = {"model": "support", "messages": messages, "id": self.metadata["message_id"]}
        assert await self.filter.outlet(body, self.metadata) is body

    async def plain(self):
        await self.inlet()
        await self.request()
        await self.say("On its way.")
        await self.outlet("On its way.")


def play(function, scene):
    async def whole():
        await asyncio.create_task(scene())
        await asyncio.sleep(0)

    asyncio.run(whole())
    for sender in function._senders.values():
        assert sender.flush(20)


def test_a_plain_answer(function, mcpd):
    chat = Chat(function, mcpd)
    play(function, chat.plain)
    root, call = mcpd.one("chat"), mcpd.one("model_call")
    assert (root["status"], root["input"], root["output"]) == ("ok", "Where is my order?", "On its way.")
    assert root["trace_id"] == function.trace_of("c-1", "m-1")
    assert root["entity_name"] == "Support"
    assert root["correlation"]["thread_id"] == "c-1"
    assert root["correlation"]["user_id"] == "u-1"
    assert (call["status"], call["model"], call["provider"]) == ("ok", "gpt-stub", "openai")
    assert call["parent_span_id"] == root["span_id"]
    assert call["input"][0] == {"role": "system", "content": "Be kind."}
    assert call["output"] == {"role": "assistant", "content": "On its way. "}
    assert call["usage"] == {
        "input_tokens": 1000,
        "output_tokens": 40,
        "total_tokens": 1040,
        "input_details": {"text": 400, "cache_read": 600},
        "output_details": {"text": 32, "reasoning": 8},
    }
    assert call["attributes"]["gen_ai.response.finish_reasons"] == ["stop"]
    assert call["attributes"]["mcpd.time_to_first_token_ms"] >= 0
    everything = json.dumps(list(mcpd.spans.values()))
    assert "Mia" not in everything
    assert "example.com" not in everything
    assert function.shared._turns == {}


def test_tools(function, mcpd):
    chat = Chat(function, mcpd)

    async def scene():
        await chat.inlet()
        await chat.request(tools=[{}, {}])
        await chat.call(("get_order", '{"id": 7}'), ("get_weather", '{"city": "Ghent"}'))
        await asyncio.sleep(0.05)
        await chat.request(
            {"role": "assistant", "tool_calls": []},
            {"role": "tool", "tool_call_id": "call-0", "content": '{"status": "sent"}'},
            {"role": "tool", "tool_call_id": "call-1", "content": "Error: no such city"},
        )
        await chat.say("It was sent.")
        await chat.outlet("It was sent.")

    play(function, scene)
    first, second = sorted(mcpd.named("model_call"), key=lambda span: span["start_time"])
    asked = [tool["function"]["arguments"] for tool in first["output"]["tool_calls"]]
    assert asked == ['{"id": 7}', '{"city": "Ghent"}']
    order, weather = mcpd.one("get_order"), mcpd.one("get_weather")
    assert (order["status"], order["input"], order["output"]) == ("ok", {"id": 7}, {"status": "sent"})
    assert weather["status"] == "error"
    assert weather["error"] == {"kind": "tool_error", "message": "Error: no such city"}
    for tool in (order, weather):
        assert first["end_time"] <= tool["start_time"] < tool["end_time"] <= second["start_time"]
    assert mcpd.one("chat")["status"] == "ok"


def test_a_stopped_answer(function, mcpd):
    chat = Chat(function, mcpd)

    async def turn():
        await chat.inlet()
        await chat.request()
        await chat.chunk({"content": "On its "})
        await asyncio.sleep(30)

    async def scene():
        task = asyncio.create_task(turn())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    play(function, scene)
    assert mcpd.one("chat")["status"] == "cancelled"
    assert mcpd.one("chat")["output"] == "On its "
    assert mcpd.one("model_call")["status"] == "cancelled"
    assert all("end_time" in span for span in mcpd.spans.values())


def test_a_refused_call(function, mcpd):
    chat = Chat(function, mcpd)

    async def turn():
        await chat.inlet()
        await chat.request()
        raise RuntimeError("the provider said no")

    async def scene():
        with pytest.raises(RuntimeError):
            await asyncio.create_task(turn())

    play(function, scene)
    for name in ("chat", "model_call"):
        assert mcpd.one(name)["status"] == "error"
        assert mcpd.one(name)["error"] == {"kind": "RuntimeError", "message": "the provider said no"}


def test_a_task_that_ends_without_an_outlet(function, mcpd, monkeypatch):
    monkeypatch.setattr(function, "GRACE", 0.05)
    chat = Chat(function, mcpd)

    async def turn():
        await chat.inlet()
        await chat.request()

    async def scene():
        await asyncio.create_task(turn())
        await asyncio.sleep(0.2)

    play(function, scene)
    assert mcpd.one("chat")["error"]["message"] == "The model gave no answer"


def test_the_reason_of_a_refusal_comes_from_the_chat(function, mcpd, monkeypatch):
    monkeypatch.setattr(function, "GRACE", 0.05)
    chat = Chat(function, mcpd)

    class Chats:
        @staticmethod
        async def get_message_by_id_and_message_id(chat_id, message_id):
            assert (chat_id, message_id) == ("c-1", "m-1")
            return {"error": {"content": "the model is overloaded"}}

    for name in ("open_webui", "open_webui.models", "open_webui.models.chats"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["open_webui.models.chats"].Chats = Chats

    async def turn():
        await chat.inlet()
        await chat.request()

    async def scene():
        await asyncio.create_task(turn())
        await asyncio.sleep(0.2)

    play(function, scene)
    for name in ("chat", "model_call"):
        assert mcpd.one(name)["error"]["message"] == "the model is overloaded"


def test_an_answer_without_a_stream(function, mcpd):
    chat = Chat(function, mcpd)

    async def scene():
        await chat.inlet()
        await chat.request(stream=False)
        await chat.outlet("On its way.", usage=USAGE, finish_reason="stop")

    play(function, scene)
    call = mcpd.one("model_call")
    assert call["output"]["content"] == "On its way."
    assert call["usage"]["input_tokens"] == 1000
    assert call["status"] == "ok"


def test_the_responses_api(function, mcpd):
    chat = Chat(function, mcpd)
    output = [
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Hm."}]},
        {"type": "message", "content": [{"type": "output_text", "text": "Hello."}]},
        {"type": "function_call", "call_id": "call-9", "name": "get_order", "arguments": "{}"},
    ]
    usage = {"input_tokens": 9, "output_tokens": 3, "output_tokens_details": {"reasoning_tokens": 1}}

    async def scene():
        await chat.inlet()
        await chat.request()
        for event in (
            {"type": "response.output_text.delta", "delta": "Hello."},
            {
                "type": "response.completed",
                "response": {"status": "completed", "output": output, "usage": usage},
            },
        ):
            assert await chat.filter.stream(event, chat.metadata) is event
        await chat.outlet("Hello.")

    play(function, scene)
    call = mcpd.one("model_call")
    assert call["output"]["content"] == "Hello."
    assert call["output"]["reasoning"] == "Hm."
    assert call["usage"]["output_details"] == {"text": 2, "reasoning": 1}
    assert mcpd.one("get_order")


def test_content_off(function, mcpd):
    chat = Chat(function, mcpd, content="private question")
    chat.filter.valves = chat.filter.Valves(endpoint=mcpd.url, content=False)

    async def scene():
        await chat.inlet()
        await chat.request()
        await chat.call(("get_order", '{"private": 1}'))
        await chat.request({"role": "tool", "tool_call_id": "call-0", "content": "Error: private"})
        await chat.say("private answer")
        await chat.outlet("private answer")

    play(function, scene)
    everything = json.dumps(list(mcpd.spans.values()))
    assert "private" not in everything
    assert "Be kind" not in everything
    assert mcpd.one("get_order")["status"] == "error"
    assert len(mcpd.named("model_call")) == 2


def test_a_temporary_chat_is_not_recorded(function, mcpd):
    play(function, Chat(function, mcpd, chat="temporary:s-1:x").plain)
    assert mcpd.batches == 0


def test_sources_and_images(function, mcpd):
    image = "data:image/png;base64," + "A" * 5_000
    parts = [{"type": "text", "text": "What is this?"}, {"type": "image_url", "image_url": {"url": image}}]
    chat = Chat(function, mcpd, content=parts)

    async def scene():
        await chat.inlet()
        chat.metadata["sources"] = [
            {"source": {"name": "faq.md"}, "document": ["We ship on Friday."], "distances": [0.8]}
        ]
        await chat.request()
        await chat.say("A cat.")
        await chat.outlet("A cat.")

    play(function, scene)
    found = mcpd.one("retrieval")
    assert found["output"] == [{"name": "faq.md", "documents": ["We ship on Friday."], "scores": [0.8]}]
    assert "AAAA" not in json.dumps(list(mcpd.spans.values()))
    assert "[image/png, 5022 characters]" in json.dumps(mcpd.one("model_call")["input"])


def test_calls_without_ids_and_two_chats_at_once(function, mcpd):
    chats = [Chat(function, mcpd, chat="", message=None, content=str(number)) for number in range(5)]

    async def scene():
        await asyncio.gather(*(chat.plain() for chat in chats))

    play(function, scene)
    assert sorted(root["input"] for root in mcpd.named("chat")) == ["0", "1", "2", "3", "4"]
    assert len({root["trace_id"] for root in mcpd.named("chat")}) == 5
    assert "thread_id" not in mcpd.named("chat")[0]["correlation"]


def test_an_answer_that_goes_on(function, mcpd):
    chat = Chat(function, mcpd)

    async def scene():
        await chat.plain()
        await chat.request()  # "continue" comes without an inlet
        await chat.say("And more.")
        await chat.outlet("And more.")

    play(function, scene)
    assert len({root["trace_id"] for root in mcpd.named("chat")}) == 2


def test_long_prompts(function, mcpd):
    chat = Chat(function, mcpd)
    chat.messages += [{"role": "user", "content": f"{number} " + "x" * 50_000} for number in range(20)]
    play(function, chat.plain)
    prompt = mcpd.one("model_call")["input"]
    assert prompt[0]["content"] == "Be kind."
    assert "older messages left out" in prompt[1]["content"]
    assert prompt[-1]["content"].startswith("19 ")
    assert len(json.dumps(prompt)) < 300_000


def test_a_dead_mcpd_costs_one_line_and_no_time(function, mcpd, caplog, monkeypatch):
    monkeypatch.setattr(function, "PAUSES", (0.05,))
    mcpd.close()
    chat = Chat(function, mcpd)

    async def scene():
        started = time.monotonic()
        for number in range(20):
            chat.metadata = {**chat.metadata, "message_id": f"m-{number}"}
            await chat.plain()
        assert time.monotonic() - started < 1
        await asyncio.sleep(1)

    with caplog.at_level(logging.WARNING):
        asyncio.run(scene())
    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == 1, lines
    assert "no answer from" in lines[0]
    assert "In a container, localhost is the container itself" in lines[0]


def test_spans_wait_for_mcpd_to_come_back(function, mcpd, monkeypatch):
    monkeypatch.setattr(function, "PAUSES", (0.05,))
    mcpd.status = 503
    chat = Chat(function, mcpd)

    async def scene():
        await chat.plain()
        await asyncio.sleep(0.5)
        mcpd.status = 200

    play(function, scene)
    assert mcpd.one("chat")["status"] == "ok"


def test_a_wrong_key(function, mcpd, caplog):
    mcpd.status = 401
    with caplog.at_level(logging.WARNING):
        play(function, Chat(function, mcpd, api_key="wrong-key").plain)
    assert mcpd.keys == {"Bearer wrong-key"}
    (record,) = caplog.records
    assert "refused the key (401)" in record.getMessage()
    assert "wrong-key" not in record.getMessage()


def test_a_fault_never_reaches_the_chat(function, mcpd, caplog, monkeypatch):
    monkeypatch.setattr(function.Turn, "calling", lambda *_: 1 / 0)
    monkeypatch.setattr(function.Turn, "heard", lambda *_: 1 / 0)
    monkeypatch.setattr(function.Turn, "answered", lambda *_: 1 / 0)
    with caplog.at_level(logging.WARNING):
        asyncio.run(Chat(function, mcpd).plain())
    assert 1 <= len(caplog.records) <= 3


def test_the_variables(function, mcpd, monkeypatch):
    monkeypatch.setenv("MCPD_ENDPOINT", mcpd.url + "/")
    monkeypatch.setenv("MCPD_API_KEY", "from-env")
    monkeypatch.setenv("MCPD_PROJECT", "shop")
    chat = Chat(function, mcpd)
    chat.filter.valves = chat.filter.Valves()
    play(function, chat.plain)
    assert mcpd.keys == {"Bearer from-env"}
    assert mcpd.one("chat")["correlation"]["project"] == "shop"
    assert "from-env" not in json.dumps(chat.filter.Valves.model_json_schema())
