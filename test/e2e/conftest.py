"""The real Open WebUI in its own container, with the functions imported as an admin does it."""

import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from uuid import uuid4

import pytest
from stub import Model

ROOT = Path(__file__).parent.parent.parent
IMAGE = os.environ.get("OPEN_WEBUI_IMAGE", "ghcr.io/open-webui/open-webui:v0.14.3-slim")
MCPD = os.environ["MCPD_TEST_ENDPOINT"]
"""A daemon without keys. The tests read their runs back from it."""
TOOLS = '''
class Tools:
    async def get_order(self, number: int) -> dict:
        """
        Look up an order.
        :param number: The number of the order
        """
        import asyncio
        await asyncio.sleep(0.3)
        return {"number": number, "status": "sent on Friday"}

    async def get_weather(self, city: str) -> str:
        """
        Look up the weather.
        :param city: The name of the city
        """
        return "Error: the weather service is down"
'''


def call(url, body=None, token=None, method=None):
    headers = {"content-type": "application/json"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            said = response.read()
    except urllib.error.HTTPError as error:
        raise AssertionError(f"{url} answered {error.code}: {error.read().decode()[:2000]}") from None
    return json.loads(said) if said[:1] in (b"{", b"[", b'"', b"t", b"f", b"n") else said.decode()


def until(ready, seconds=40):
    end = time.monotonic() + seconds
    while True:
        found = ready()
        if found or time.monotonic() > end:
            return found
        time.sleep(0.25)


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Run:
    """One trace, read back from mcpd."""

    def __init__(self, detail):
        if folder := os.environ.get("KEEP_RUNS"):
            Path(folder).mkdir(exist_ok=True)
            (Path(folder) / f"{detail['trace']['trace_id']}.json").write_text(json.dumps(detail, indent=1))
        self.detail = detail
        self.trace = detail["trace"]
        self.spans = detail["spans"]
        (self.root,) = [span for span in self.spans if span["is_root"]]
        self.text = json.dumps(detail)

    def named(self, name):
        return [span for span in self.spans if span["name"] == name]


class OpenWebUI:
    def __init__(self, model):
        port = free_port()
        self.name = f"mcpd-open-webui-test-{port}"
        self.url = f"http://127.0.0.1:{port}"
        env = {
            "PORT": port,
            "ENABLE_OLLAMA_API": "false",
            "OPENAI_API_BASE_URLS": f"{model.url}/v1",
            "OPENAI_API_KEYS": "stub",
            "BYPASS_EMBEDDING_AND_RETRIEVAL": "true",
            "DEFAULT_MODEL_METADATA": '{"capabilities": {"usage": true}}',
            "WEBUI_SECRET_KEY": "secret-of-the-test",
            "OFFLINE_MODE": "true",
            "ANONYMIZED_TELEMETRY": "false",
            **json.loads(os.environ.get("OPEN_WEBUI_ENV", "{}")),
        }
        given = [part for key, value in env.items() for part in ("-e", f"{key}={value}")]
        docker = ["docker", "run", "-d", "--network", "host", "--name", self.name, *given, IMAGE]
        subprocess.run(docker, check=True, stdout=subprocess.DEVNULL)

        def up():
            try:
                return call(f"{self.url}/health")
            except (OSError, AssertionError):
                return None

        assert until(up, 240), self.log()
        person = {"name": "Mia Muster", "email": "mia@example.com", "password": "Correct-horse-7"}
        self.person = person
        self.token = call(f"{self.url}/api/v1/auths/signup", person)["token"]
        until(lambda: "stub-1" in json.dumps(self.api("models")), 60)
        for name in ("mcpd", "mcpd_feedback"):
            content = (ROOT / "functions" / f"{name}.py").read_text()
            form = {"id": name, "name": name, "content": content, "meta": {"description": "test"}}
            self.api("v1/functions/create", form)
            self.api(f"v1/functions/id/{name}/toggle", {})
        self.api("v1/functions/id/mcpd/toggle/global", {})
        meta = {"description": "Orders and the weather"}
        self.api("v1/tools/create", {"id": "desk", "name": "Desk", "content": TOOLS, "meta": meta})

    def api(self, path, body=None):
        return call(f"{self.url}/api/{path}", body, self.token)

    def record(self, project, **valves):
        """Point the function at a project of its own for each test."""
        self.project = project
        settings = {"endpoint": MCPD, "project": project, "api_key": "", "content": True, **valves}
        self.api("v1/functions/id/mcpd/valves/update", settings)

    def ask(self, text, chat=None, parent=None, wait=True, **more):
        """A message as the interface sends it. Gives the chat and the id of the answer."""
        question, answer = str(uuid4()), str(uuid4())
        message = {
            "id": question,
            "parentId": parent,
            "childrenIds": [answer],
            "role": "user",
            "content": text,
            "timestamp": int(time.time()),
            "models": ["stub-1"],
        }
        body = {
            "model": "stub-1",
            "messages": [{"role": "user", "content": text}],
            "stream": True,
            "session_id": "session-of-the-test",
            "id": answer,
            "parent_id": parent,
            "user_message": message,
            "background_tasks": {"title_generation": True, "tags_generation": True},
            **({"chat_id": chat} if chat else {}),
            **more,
        }
        started = self.api("chat/completions", body)
        self.started = started
        chat = chat or started["chat_id"]
        if wait:
            assert until(lambda: self.answer(chat, answer).get("done"), 60), self.log()[-5000:]
        return chat, answer

    def stop(self, chat):
        if tasks := self.started.get("task_ids"):  # before 0.14
            self.api(f"tasks/stop/{tasks[0]}", {})
        else:
            self.api(f"v1/chats/{chat}/runs/cancel", {})

    def answer(self, chat, message):
        found = self.api(f"v1/chats/{chat}")
        return found["chat"]["history"]["messages"].get(message) or {}

    def log(self):
        done = subprocess.run(["docker", "logs", self.name], capture_output=True, text=True, check=False)
        return done.stdout + done.stderr

    def close(self):
        subprocess.run(["docker", "rm", "-f", self.name], check=False, stdout=subprocess.DEVNULL)

    def runs(self, count=1):
        """The runs of this project, oldest first, once `count` of them are over."""

        def over():
            found = call(f"{MCPD}/v1/api/traces?project={self.project}&limit=100")["traces"]
            return found if len([one for one in found if one.get("end_time")]) >= count else None

        found = until(over)
        assert found, f"no {count} ended runs in {self.project}\n{self.log()[-5000:]}"
        found.sort(key=lambda one: one["start_time"])
        return [self.run(one["trace_id"]) for one in found]

    def run(self, trace_id):
        where = f"project={self.project}&include=feedback"
        return Run(call(f"{MCPD}/v1/api/traces/{trace_id}?{where}"))


@pytest.fixture(scope="session")
def model():
    stub = Model()
    yield stub
    stub.shutdown()


@pytest.fixture(scope="session")
def server(model):
    webui = OpenWebUI(model)
    yield webui
    if keep := os.environ.get("KEEP_RUNS"):
        Path(keep).mkdir(exist_ok=True)
        (Path(keep) / "open-webui.log").write_text(webui.log())
    webui.close()


@pytest.fixture
def webui(server, request):
    name = "".join(part if part.isalnum() else "-" for part in request.node.name)
    server.record(f"{name}-{int(time.time())}")
    return server
