"""A model server that speaks the OpenAI chat completions API, on this machine."""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def prose(message):
    content = message.get("content") or ""
    return content if isinstance(content, str) else "\n".join(part.get("text", "") for part in content)


class Refusing(ThreadingHTTPServer):
    """An mcpd that takes no key."""

    daemon_threads = True

    def __init__(self):
        server = self
        self.requests = 0

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                server.requests += 1
                self.send_response(401)
                self.end_headers()

            def log_message(self, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()


class Model(ThreadingHTTPServer):
    """The last message of the user names the case: `case:tools`."""

    daemon_threads = True

    def __init__(self):
        server = self
        self.seen = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.reply(
                    {"object": "list", "data": [{"id": "stub-1", "object": "model", "owned_by": "stub"}]}
                )

            def do_POST(self):
                asked = json.loads(self.rfile.read(int(self.headers["content-length"])))
                if self.path.endswith("/embeddings"):
                    texts = asked["input"] if isinstance(asked["input"], list) else [asked["input"]]
                    data = [{"index": i, "embedding": [1.0, 0.5, 0.25]} for i in range(len(texts))]
                    self.reply(
                        {"object": "list", "data": data, "model": "stub", "usage": {"prompt_tokens": 1}}
                    )
                    return
                server.seen.append(asked)
                server.answer(self, asked)

            def reply(self, value, status=200):
                body = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def answer(self, request, asked):
        text, calls, pace, status = self.choose(asked)
        if status:
            request.reply({"error": {"message": "the stub refused this", "type": "refused"}}, status)
            return
        usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 40,
            "total_tokens": 1040,
            "prompt_tokens_details": {"cached_tokens": 600},
            "completion_tokens_details": {"reasoning_tokens": 8},
        }
        number = len(self.seen)
        base = {"id": f"answer-{number}", "created": int(time.time()), "model": "stub-1-2027"}
        tools = [
            {
                "index": index,
                "id": f"call_{number}_{index}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
            for index, (name, arguments) in enumerate(calls)
        ]
        finish = "tool_calls" if tools else "stop"
        if not asked.get("stream"):
            message = {
                "role": "assistant",
                "content": text or None,
                **({"tool_calls": tools} if tools else {}),
            }
            choice = {"index": 0, "message": message, "finish_reason": finish}
            request.reply({**base, "object": "chat.completion", "choices": [choice], "usage": usage})
            return
        request.send_response(200)
        request.send_header("content-type", "text/event-stream")
        request.send_header("connection", "close")
        request.end_headers()

        def send(**more):
            chunk = {**base, "object": "chat.completion.chunk", **more}
            request.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            request.wfile.flush()

        def delta(value, reason=None):
            send(choices=[{"index": 0, "delta": value, "finish_reason": reason}])

        try:
            delta({"role": "assistant", "content": ""})
            for word in re.findall(r"\S+\s*", text):
                delta({"content": word})
                time.sleep(pace)
            if tools:
                delta({"tool_calls": tools})
            delta({}, finish)
            send(choices=[], usage=usage)
            request.wfile.write(b"data: [DONE]\n\n")
        except OSError:
            pass  # the answer was stopped
        request.close_connection = True

    def choose(self, asked):
        """Text, tool calls, seconds between two words, and the status of a refusal."""
        messages = asked["messages"]
        last = max(index for index, message in enumerate(messages) if message["role"] == "user")
        question = prose(messages[last])
        results = [message for message in messages[last + 1 :] if message["role"] == "tool"]

        def case(name):
            return f"case:{name}" in question

        if question.lstrip().startswith("### Task"):  # a title, tags, follow-up questions
            return '{"title": "A short title", "tags": [], "follow_ups": []}', [], 0, None
        if results:
            return f"Done with {len(results)} results.", [], 0.01, None
        if case("tools") and asked.get("tools"):
            return (
                "I will look.",
                [("get_order", {"number": 7}), ("get_weather", {"city": "Ghent"})],
                0.01,
                None,
            )
        if case("slow"):
            return "one two three four five six seven eight nine ten " * 6, [], 0.5, None
        if case("refused"):
            return "", [], 0, 400
        return "Hello from the stub.", [], 0.02, None
