"""
title: mcpd
author: mcpd
author_url: https://mcpd.sh/integrations/open-webui
git_url: https://github.com/loruorg/mcpd-open-webui
version: 0.1.0
license: Apache-2.0
required_open_webui_version: 0.11.2
description: Records each chat turn as a trace in mcpd: every model call with its prompt, answer, tokens and time, the tool calls and the sources. mcpd is open source, on your own server or hosted.
"""

import asyncio
import atexit
import gzip
import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict, deque
from datetime import UTC, datetime
from typing import Any, Optional

from pydantic import BaseModel, Field

try:
    from open_webui.env import VERSION as OPEN_WEBUI
except ImportError:
    OPEN_WEBUI = None

VERSION = "0.1.0"
DEFAULT_ENDPOINT = "http://localhost:4317"
MAX_TURNS = 1_000
MAX_TEXT = 64_000
"""Characters of one text."""
MAX_PROMPT = 256_000
"""Characters of all messages of a model call."""
MAX_SPANS = 2_000
MAX_WAITING = 16_000_000
"""Bytes of spans that wait while mcpd does not answer. The oldest go first."""
BATCH = 2_000_000
TIMEOUT = 5.0
PAUSES = (2.0, 5.0, 15.0, 30.0, 60.0)
"""Seconds between two tries while mcpd does not answer."""
GRACE = 5.0
"""Seconds that the outlet may come after the end of the task."""
EXIT = 2.0
"""Seconds that the server may wait for the last spans when it stops."""
IDLE = 60.0
"""A sender without work ends after this long. The next span starts it again."""

log = logging.getLogger(__name__)


class Filter:
    """Only watches. Each hook returns what it was given, and never raises."""

    class Valves(BaseModel):
        endpoint: str = Field(
            default="",
            title="Endpoint",
            description="Address of mcpd as this server sees it. Hosted: https://api.mcpd.sh. "
            "Empty: MCPD_ENDPOINT, or http://localhost:4317",
            json_schema_extra={"input": {"type": "text"}},
        )
        api_key: str = Field(
            default="",
            title="Ingest key",
            description="An ingest key of the mcpd project. Empty: MCPD_API_KEY. A local mcpd without keys needs none",
            json_schema_extra={"input": {"type": "password"}},
        )
        project: str = Field(
            default="",
            title="Project",
            description="Empty: MCPD_PROJECT, or default",
            json_schema_extra={"input": {"type": "text"}},
        )
        content: bool = Field(
            default=True,
            title="Record prompts and answers",
            description="Off keeps times, tokens, models and tool names, and leaves out every text",
        )
        priority: int = Field(
            default=100,
            description="Filters with a lower number run first. A high one records what the model really gets",
        )

    def __init__(self):
        self.valves = self.Valves()
        self._turns: OrderedDict[str, Turn] = OrderedDict()
        self._ended: OrderedDict[str, None] = OrderedDict()
        self._late: set[asyncio.Task] = set()

    async def inlet(self, body, __user__=None, __metadata__=None, __model__=None):
        try:
            self._open(body, __user__ or {}, __metadata__, __model__ or {})
        except Exception:
            _fault()
        return body

    async def request(self, body, __user__=None, __metadata__=None, __model__=None):
        try:
            # An answer that goes on after an approval or a "continue" comes without an inlet.
            turn = self._find(__metadata__) or self._open(body, __user__ or {}, __metadata__, __model__ or {})
            if turn:
                turn.calling(body, time.time())
        except Exception:
            _fault()
        return body

    async def stream(self, event, __metadata__=None):
        try:
            turn = self._find(__metadata__)
            if turn:
                turn.heard(event, time.time())
        except Exception:
            _fault()
        return event

    async def outlet(self, body, __metadata__=None):
        try:
            turn = self._find(__metadata__)
            if turn:
                turn.answered(body, time.time())
                self._forget(turn)
        except Exception:
            _fault()
        return body

    def _find(self, metadata) -> Optional["Turn"]:
        return self._turns.get(_key(metadata)) if metadata else None

    def _open(self, body, user, metadata, model) -> Optional["Turn"]:
        # A temporary chat is one that its user does not want kept.
        if not metadata or str(metadata.get("chat_id") or "").startswith(("temporary:", "local:")):
            return None
        key = _key(metadata)
        if known := self._turns.get(key):
            return known
        target = Target(self.valves)
        turn = Turn(target, metadata, user, model, again=key in self._ended)
        self._turns[key] = turn
        while len(self._turns) > MAX_TURNS:
            self._turns.popitem(last=False)[1].closed(time.time(), "unset")
        turn.asked(body, time.time())
        task = asyncio.current_task()
        if task:
            task.add_done_callback(lambda task: self._left(turn, task))
        return turn

    def _left(self, turn: "Turn", task: asyncio.Task) -> None:
        """The task that opened a turn is over. Without an outlet the turn was stopped, or it failed."""
        try:
            if self._turns.get(turn.key) is not turn:
                return
            if task.cancelled():
                self._drop(turn, "cancelled")
            elif error := task.exception():
                self._drop(turn, "error", error)
            else:
                late = asyncio.get_running_loop().create_task(self._unanswered(turn))
                self._late.add(late)  # a task that nobody holds can vanish
                late.add_done_callback(self._late.discard)
        except Exception:
            _fault()

    async def _unanswered(self, turn: "Turn") -> None:
        """The outlet can still be on its way in a task of its own. If not, the chat knows what went wrong."""
        await asyncio.sleep(GRACE)
        if self._turns.get(turn.key) is turn:
            self._drop(turn, error=await _error_in_chat(turn.metadata))

    def _drop(self, turn: "Turn", status: Optional[str] = None, error: Any = None) -> None:
        if self._turns.get(turn.key) is turn:
            turn.closed(time.time(), status, error)
            self._forget(turn)

    def _forget(self, turn: "Turn") -> None:
        self._turns.pop(turn.key, None)
        self._ended[turn.key] = None
        while len(self._ended) > MAX_TURNS:
            self._ended.popitem(last=False)


class Call:
    """One call to the model, put together from its stream."""

    def __init__(self, span, started):
        self.span = span
        self.started = started
        self.last = None
        self.first = None
        self.text: list[str] = []
        self.reasoning: list[str] = []
        self.tools: OrderedDict[Any, dict] = OrderedDict()
        self.finish = None
        self.usage = None
        self.model = None
        self.error = None

    def heard(self, event, at) -> None:
        if not isinstance(event, dict):
            return
        self.last = at
        if event.get("error"):
            self.error = event["error"]
        kind = event.get("type")
        if isinstance(kind, str) and kind.startswith("response."):
            self._heard_response(kind, event, at)
            return
        self.model = event.get("model") or self.model
        self.usage = event.get("usage") or self.usage
        for choice in event.get("choices") or []:
            delta = choice.get("delta") or choice.get("message") or {}
            text = delta.get("content")
            thought = delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking")
            if isinstance(text, str) and text:
                self.text.append(text)
            if isinstance(thought, str) and thought:
                self.reasoning.append(thought)
            for part in delta.get("tool_calls") or []:
                self._heard_tool(part)
            if self.first is None and (text or thought or delta.get("tool_calls")):
                self.first = at
            self.finish = choice.get("finish_reason") or self.finish

    def _heard_tool(self, part) -> None:
        function = part.get("function") or {}
        index = part.get("index")
        known = self.tools.setdefault(
            index if index is not None else part.get("id"), {"id": None, "name": "", "arguments": []}
        )
        known["id"] = part.get("id") or known["id"]
        known["name"] = function.get("name") or known["name"]
        arguments = function.get("arguments")
        if arguments:
            known["arguments"].append(arguments if isinstance(arguments, str) else json.dumps(arguments))

    def _heard_response(self, kind, event, at) -> None:
        """An event of a connection that speaks the Responses API."""
        if self.first is None and kind.endswith(".delta"):
            self.first = at
        if kind not in ("response.completed", "response.incomplete", "response.failed"):
            return
        response = event.get("response") or {}
        self.model = response.get("model") or self.model
        self.usage = response.get("usage") or self.usage
        self.finish = response.get("status") or self.finish
        self.error = response.get("error") or self.error
        for item in response.get("output") or []:
            if item.get("type") == "function_call":
                self._heard_tool({"id": item.get("call_id"), "function": item})
            for part in (item.get("content") or []) + (item.get("summary") or []):
                if isinstance(part.get("text"), str):
                    (self.reasoning if item.get("type") == "reasoning" else self.text).append(part["text"])

    def message(self) -> dict:
        said: dict = {"role": "assistant"}
        if self.text:
            said["content"] = "".join(self.text)
        if self.reasoning:
            said["reasoning"] = "".join(self.reasoning)
        if self.tools:
            said["tool_calls"] = [
                {
                    "id": tool["id"],
                    "type": "function",
                    "function": {"name": tool["name"], "arguments": "".join(tool["arguments"])},
                }
                for tool in self.tools.values()
            ]
        return said


class Turn:
    """A message of a user and the work on its answer, as one trace."""

    def __init__(self, target, metadata, user, model, again=False):
        self.key = _key(metadata)
        self.metadata = metadata  # held, so that no other turn gets the same id()
        self.target = target
        self.calls: list[Call] = []
        self.asked_at = 0.0
        chat, message = metadata.get("chat_id"), metadata.get("message_id")
        info = model.get("info") if isinstance(model.get("info"), dict) else {}
        self.model = info.get("base_model_id") or model.get("id")
        self.provider = model.get("owned_by")
        # The same answer can be worked on twice, when its user asks to go on with it.
        self.trace = trace_of(chat, message) if message and not again else os.urandom(16).hex()
        correlation = {
            "project": target.project,
            "service_name": "open-webui",
            "service_version": OPEN_WEBUI,
            "session_id": metadata.get("session_id"),
            "thread_id": chat,
            "user_id": user.get("id") or metadata.get("user_id"),
            "run_id": message,
        }
        self.correlation = {key: str(value) for key, value in correlation.items() if value}
        self.root = self._span("chat", "agent_run", time.time(), None)
        self.root["entity_kind"] = "agent"
        self.root["entity_name"] = str(model.get("name") or self.model or "chat")
        about = {
            "open_webui.model": model.get("id"),
            "open_webui.automation": metadata.get("automation_id"),
            "open_webui.interface": "web" if metadata.get("session_id") else "api",
        }
        self.root["attributes"] = {key: value for key, value in about.items() if value}

    def asked(self, body, at) -> None:
        self.asked_at = at
        messages = body.get("messages") or []
        said = [message for message in messages if message.get("role") == "user"]
        self._input(self.root, _copy(said[-1].get("content")) if said else None)
        self._send(self.root)

    def calling(self, body, at) -> None:
        """Open WebUI is about to call the model. What the last call asked for is done."""
        messages = body.get("messages") or []
        if self.calls:
            results = {}
            for message in reversed(messages):
                if message.get("role") != "tool":
                    break
                results[message.get("tool_call_id")] = message.get("content")
            self._settle(self.calls[-1], at, results)
        else:
            self._sources(at)
        span = self._span("model_call", "model_generation", at, self.root["span_id"])
        span["model"] = str(self.model or body.get("model") or "unknown")
        if self.provider:
            span["provider"] = str(self.provider)
        settings = {key: body.get(key) for key in ("temperature", "top_p", "top_k", "max_tokens", "seed")}
        numbers = {key: value for key, value in settings.items() if type(value) in (int, float)}
        if numbers:
            span["model_parameters"] = {"has_response_format": bool(body.get("response_format")), **numbers}
        if body.get("tools"):
            span["attributes"]["open_webui.tools_offered"] = len(body["tools"])
        self._input(span, _copy(messages))
        self.calls.append(Call(span, at))
        self._send(span)

    def heard(self, event, at) -> None:
        if self.calls:
            self.calls[-1].heard(event, at)

    def answered(self, body, at) -> None:
        """The answer is complete. Without a stream, this is the first look at it."""
        messages = body.get("messages") or []
        found = [message for message in messages if message.get("id") == body.get("id")] or messages[-1:]
        message = found[0] if found and found[0].get("role") == "assistant" else {}
        call = self.calls[-1] if self.calls else None
        if call and call.last is None:
            call.last = at
            call.usage = message.get("usage") or (message.get("info") or {}).get("usage")
            call.finish = message.get("finish_reason")
            if message.get("content"):
                call.text.append(str(message["content"]))
        results = {
            item.get("call_id"): item.get("output")
            for item in message.get("output") or []
            if isinstance(item, dict) and item.get("type") == "function_call_output"
        }
        if call:
            self._settle(call, at, results)
        self._output(self.root, _copy(message.get("content")))
        failed = call is not None and call.error is not None
        if failed:
            self.root["error"] = call.span.get("error")
        self._finish(self.root, at, "error" if failed else "ok")

    def closed(self, at, status=None, error=None) -> None:
        """The turn is over and has no complete answer."""
        call = self.calls[-1] if self.calls else None
        heard = call is not None and call.last is not None
        if status is None:
            status = "error" if error or not heard else "ok" if call.finish else "cancelled"
        if call:
            if status == "error" and call.error is None and not call.finish:
                call.error = error or "The model gave no answer"
            self._settle(call, call.last if heard and call.finish else at, {}, status)
            if call.text:
                self._output(self.root, "".join(call.text))
        if status == "error":
            self.root["error"] = self._error(error or (call.error if call else None) or "The turn failed")
        self._finish(self.root, at, status)

    def _settle(self, call, at, results, status="ok") -> None:
        """End a model call, and add the tools that it asked for."""
        if "end_time" in call.span:
            return
        span, attributes = call.span, call.span["attributes"]
        if call.first is not None:
            waited = call.first - call.started
            attributes["mcpd.time_to_first_token_ms"] = round(max(0.0, waited) * 1000, 3)
        if call.finish:
            attributes["gen_ai.response.finish_reasons"] = [call.finish]
        if call.model:
            attributes["gen_ai.response.model"] = call.model
        if usage := _usage(call.usage):
            span["usage"] = usage
        said = call.message()
        if len(said) > 1:
            self._output(span, said)
        ended = call.last if call.last is not None else at
        if call.error is not None:
            span["error"] = self._error(call.error)
            self._finish(span, ended, "error")
        else:
            self._finish(
                span, ended if call.finish or status == "ok" else at, "ok" if call.finish else status
            )
        for tool in call.tools.values():
            self._tool(tool, ended, at, results, status)

    def _tool(self, tool, start, end, results, status) -> None:
        """Open WebUI has no hook for a tool, so all tools of a call have the time between two calls."""
        span = self._span(tool["name"] or "tool", "tool_call", start, self.root["span_id"])
        span["entity_kind"], span["entity_name"] = "tool", tool["name"] or "tool"
        self._input(span, _parsed("".join(tool["arguments"])))
        result = results.get(tool["id"])
        self._output(span, _parsed(result) if isinstance(result, str) else _copy(result))
        if tool["id"] in results:
            failure = _failure(result)
            if failure:
                span["error"] = self._error(failure, "tool_error")
            self._finish(span, end, "error" if failure else "ok")
        else:
            self._finish(span, end, "cancelled" if status == "cancelled" else "unset")

    def _sources(self, at) -> None:
        """What Open WebUI looked up before the first call: knowledge, files, a web search."""
        sources = self.metadata.get("sources")
        if not isinstance(sources, list) or not sources:
            return
        span = self._span("retrieval", "rag_action", self.asked_at or at, self.root["span_id"])
        span["attributes"]["open_webui.sources"] = len(sources)
        self._output(
            span,
            [
                {
                    "name": (source.get("source") or {}).get("name"),
                    "documents": _copy(source.get("document")),
                    "scores": _copy(source.get("distances")),
                }
                for source in sources
                if isinstance(source, dict)
            ],
        )
        self._finish(span, at, "ok")

    # Spans

    def _span(self, name, kind, start, parent) -> dict:
        span = {
            "trace_id": self.trace,
            "span_id": os.urandom(8).hex(),
            "name": name,
            "kind": kind,
            "status": "unset",
            "start_time": _time(start),
            "is_root": parent is None,
            "is_event": False,
            "correlation": self.correlation,
            "attributes": {},
            "received_at": "1970-01-01T00:00:00Z",
        }
        if parent:
            span["parent_span_id"] = parent
        return span

    def _finish(self, span, at, status) -> None:
        span["end_time"] = max(_time(at), span["start_time"])
        span["status"] = status
        self._send(span)

    def _send(self, span) -> None:
        self.target.sender().put({**span, "attributes": dict(span["attributes"])})

    def _input(self, span, value) -> None:
        if self.target.content and value not in (None, "", [], {}):
            span["input"] = value

    def _output(self, span, value) -> None:
        if self.target.content and value not in (None, "", [], {}):
            span["output"] = value

    def _error(self, error, kind="error") -> dict:
        """The text of a failure can quote a prompt or a file, so it follows the content setting."""
        message = error
        if isinstance(error, BaseException):
            kind, message = type(error).__name__, str(error)
        elif isinstance(error, dict):
            kind = str(error.get("type") or error.get("code") or kind)
            message = error.get("message") or error.get("detail") or json.dumps(error, default=str)
        text = str(message)[:MAX_TEXT] if self.target.content else ""
        return {"kind": kind, "message": text or kind}


def _key(metadata) -> str:
    """The turn of a hook. A plain API call has no ids, but its hooks share one metadata dict."""
    message = metadata.get("message_id")
    return f"{metadata.get('chat_id')}:{message}" if message else str(id(metadata))


def trace_of(chat_id, message_id) -> str:
    """The trace of an answer, which the function for feedback works out in the same way."""
    return hashlib.sha256(f"open-webui:{chat_id}:{message_id}".encode()).hexdigest()[:32]


async def _error_in_chat(metadata) -> Any:
    """The refusal of a provider passes no hook. Open WebUI keeps it with the message, where the user reads it."""
    try:
        from open_webui.models.chats import Chats

        chat, message = metadata.get("chat_id"), metadata.get("message_id")
        saved = await Chats.get_message_by_id_and_message_id(chat, message) if chat and message else None
        error = (saved or {}).get("error")
        return error.get("content") or error if isinstance(error, dict) else error
    except Exception:
        return None


_faults: set[str] = set()


def _fault() -> None:
    """A fault of this file costs a span, and never a chat. Each kind is in the log once."""
    import traceback

    text = traceback.format_exc(limit=-1)
    if text not in _faults and len(_faults) < 20:
        _faults.add(text)
        log.warning("mcpd: a step was not recorded. Please report this to hi@mcpd.sh\n%s", text)


def _time(at) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _copy(value, depth=0) -> Any:
    """A copy that later changes of Open WebUI do not reach. Texts are shared, and images left out."""
    if isinstance(value, str):
        if value.startswith("data:") and len(value) > 256:
            return f"[{value[5 : value.find(';')]}, {len(value)} characters]"
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth > 16:
        return "[too deep]"
    if isinstance(value, dict):
        return {str(key): _copy(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_copy(item, depth + 1) for item in value]
    return str(value)


def _parsed(text) -> Any:
    if isinstance(text, str) and text[:1] in ("{", "["):
        try:
            return json.loads(text, parse_constant=str)
        except (ValueError, RecursionError):
            pass
    return text


def _failure(result) -> Optional[str]:
    """What a failed tool said, by the rule that Open WebUI uses to mark one."""
    if isinstance(result, str) and result.strip().lower().startswith(
        ("error:", "exception:", "traceback", "http error!")
    ):
        return result
    found = _parsed(result)
    if isinstance(found, dict) and found.get("error"):
        error = found["error"]
        return error if isinstance(error, str) else json.dumps(error, default=str)
    return None


def _usage(given) -> Optional[dict]:
    """Tokens in the words of OpenAI, of the Responses API or of Ollama."""
    if not isinstance(given, dict):
        return None

    def count(*names, of=given) -> int:
        for name in names:
            value = of.get(name) if isinstance(of, dict) else None
            if type(value) is int and value > 0:
                return value
        return 0

    read = count("prompt_tokens", "input_tokens", "prompt_eval_count")
    written = count("completion_tokens", "output_tokens", "eval_count")
    if read + written == 0:
        return None
    before = given.get("prompt_tokens_details") or given.get("input_tokens_details")
    after = given.get("completion_tokens_details") or given.get("output_tokens_details")
    cached = min(read, count("cached_tokens", of=before))
    reasoning = min(written, count("reasoning_tokens", of=after))
    usage = {"input_tokens": read, "output_tokens": written, "total_tokens": read + written}
    if cached:
        usage["input_details"] = {"text": read - cached, "cache_read": cached}
    if reasoning:
        usage["output_details"] = {"text": written - reasoning, "reasoning": reasoning}
    return usage


def _clip(value) -> Any:
    if isinstance(value, str) and len(value) > MAX_TEXT:
        return f"{value[:MAX_TEXT]}… [{len(value) - MAX_TEXT} characters left out]"
    if isinstance(value, dict):
        return {key: _clip(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clip(item) for item in value]
    return value


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _short(value) -> Any:
    """Cut long texts, and drop the oldest messages when a prompt is still too long."""
    value = _clip(value)
    if len(_dump(value)) <= MAX_PROMPT:
        return value
    if isinstance(value, list):
        head = value[:1] if isinstance(value[0], dict) and value[0].get("role") == "system" else []
        room = MAX_PROMPT - len(_dump(head))
        kept: list = []
        for item in reversed(value[len(head) :]):
            room -= len(_dump(item)) + 1
            if room < 0:
                break
            kept.insert(0, item)
        if kept:
            left_out = len(value) - len(head) - len(kept)
            note = {"role": "system", "content": f"[{left_out} older messages left out of the record]"}
            return [*head, note, *kept]
    return _dump(value)[:MAX_PROMPT]


class Target:
    """Where a turn goes, read once when it begins."""

    def __init__(self, valves):
        def text(name, variable, default=""):
            return (getattr(valves, name, "") or os.environ.get(variable) or default).strip()

        self.endpoint = text("endpoint", "MCPD_ENDPOINT", DEFAULT_ENDPOINT).rstrip("/")
        self.api_key = text("api_key", "MCPD_API_KEY")
        self.project = text("project", "MCPD_PROJECT", "default")
        self.content = bool(getattr(valves, "content", True))

    def sender(self) -> "Sender":
        with _lock:
            place = (self.endpoint, self.api_key)
            if place not in _senders:
                if len(_senders) >= 8:  # an admin tried several addresses
                    _senders.popitem(last=False)
                _senders[place] = Sender(*place)
            return _senders[place]


class _StayHere(urllib.request.HTTPRedirectHandler):
    """A redirect would take the key and the prompts to another address."""

    def redirect_request(self, *_args, **_kwargs):
        return None


class Refused(Exception):
    """mcpd answered, and the same batch will not pass the next time."""


class Unreachable(Exception):
    """No answer, or one that says to come back later."""


def post(endpoint, api_key, body: bytes) -> dict:
    headers = {
        "content-type": "application/json",
        "content-encoding": "gzip",
        "user-agent": f"mcpd-open-webui/{VERSION}",
    }
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
    try:
        request = urllib.request.Request(
            f"{endpoint}/v1/ingest", gzip.compress(body, 5), headers, method="POST"
        )
        with urllib.request.build_opener(_StayHere).open(request, timeout=TIMEOUT) as response:
            answer = json.load(response)
    except urllib.error.HTTPError as error:
        with error:
            if error.code in (401, 403):
                raise Refused(
                    f"{endpoint} refused the key ({error.code}). Set the ingest key of the mcpd function"
                ) from None
            said = error.read(500).decode("utf-8", "replace")
            line = f"{endpoint} answered {error.code}: {said}"
            retry = error.code in (408, 425, 429) or error.code >= 500
            raise (Unreachable if retry else Refused)(line) from None
    except ValueError as error:
        raise Refused(f"{endpoint} is not the address of an mcpd: {error}") from None
    except OSError as error:
        why = getattr(error, "reason", None) or error
        hint = ""
        if "localhost" in endpoint or "127.0.0.1" in endpoint:
            hint = ". In a container, localhost is the container itself"
        raise Unreachable(
            f"no answer from {endpoint} ({why}). Start mcpd, or set the endpoint{hint}"
        ) from None
    return answer if isinstance(answer, dict) else {}


class Sender:
    """One thread that turns spans into requests, so that no chat waits for mcpd."""

    def __init__(self, endpoint, api_key):
        self._place = (endpoint, api_key)
        self._spans: deque = deque(maxlen=MAX_SPANS)
        self._waiting: OrderedDict[tuple, bytes] = OrderedDict()
        self._size = 0
        self._changed = threading.Condition()
        self._thread: Optional[threading.Thread] = None
        self._failures = 0
        atexit.register(self.flush, EXIT)

    def put(self, span) -> None:
        with self._changed:
            self._spans.append(span)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="mcpd", daemon=True)
                self._thread.start()
            self._changed.notify_all()

    def flush(self, limit=5.0) -> bool:
        """Wait until everything is sent. For tests, and for the end of the process."""
        with self._changed:
            return self._changed.wait_for(lambda: not self._spans and not self._waiting, limit)

    def _run(self) -> None:
        while True:
            with self._changed:
                if not self._spans and not self._waiting:
                    self._changed.notify_all()
                    if not self._changed.wait_for(lambda: self._spans, IDLE):
                        self._thread = None
                        return
            time.sleep(0.2)  # the spans of one step come together
            try:
                self._pack()
                self._post()
            except Exception:
                _fault()

    def _pack(self) -> None:
        while self._spans:
            span = self._spans.popleft()
            for name in ("input", "output"):
                if name in span:
                    span[name] = _short(span[name])
            body = _dump(span).encode("utf-8", "replace")
            key = (span["trace_id"], span["span_id"])
            self._size += len(body) - len(self._waiting.pop(key, b""))
            self._waiting[key] = body
            while self._size > MAX_WAITING and len(self._waiting) > 1:
                self._size -= len(self._waiting.popitem(last=False)[1])

    def _post(self) -> None:
        while self._waiting:
            batch, size = [], 0
            for key, body in self._waiting.items():
                batch.append(key)
                size += len(body)
                if size >= BATCH:
                    break
            data = b'{"spans":[' + b",".join(self._waiting[key] for key in batch) + b"]}"
            try:
                answer = post(*self._place, data)
            except Unreachable as error:
                pause = PAUSES[min(self._failures, len(PAUSES) - 1)]
                self._failed(error)
                time.sleep(pause)
                return
            except Refused as error:
                self._failed(error)
            else:
                self._failures = 0
                errors = answer.get("errors")
                if errors:
                    log.warning("mcpd did not take a span: %s", errors[0].get("message"))
            for key in batch:
                self._size -= len(self._waiting.pop(key))

    def _failed(self, error) -> None:
        """One line for each outage, then silence until mcpd answers again."""
        self._failures += 1
        if self._failures == 1:
            log.warning("mcpd: chats are not recorded: %s", error)


_lock = threading.Lock()
_senders: OrderedDict[tuple, Sender] = OrderedDict()
