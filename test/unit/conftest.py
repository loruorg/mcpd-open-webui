import gzip
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

FUNCTIONS = Path(__file__).parent.parent.parent / "functions"


class Mcpd:
    """Keeps the newest state of each span, as mcpd does."""

    def __init__(self):
        self.spans, self.feedback, self.keys = {}, [], set()
        self.batches, self.status = 0, 200
        self.changed = threading.Condition()
        keeper = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["content-length"]))
                batch = json.loads(gzip.decompress(body))
                with keeper.changed:
                    keeper.batches += 1
                    keeper.keys.add(self.headers.get("authorization"))
                    status = keeper.status
                    if status == 200:
                        for span in batch.get("spans") or []:
                            keeper.spans[span["span_id"]] = span
                        keeper.feedback += batch.get("feedback") or []
                    keeper.changed.notify_all()
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b'{"accepted": 1, "rejected": 0, "duplicate": 0}')

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def named(self, name):
        return [span for span in self.spans.values() if span["name"] == name]

    def one(self, name):
        (span,) = self.named(name)
        return span

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def mcpd():
    server = Mcpd()
    yield server
    server.close()


def load(name):
    spec = importlib.util.spec_from_file_location(f"function_{name}", FUNCTIONS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def function():
    """A fresh copy of the filter, as Open WebUI loads it."""
    module = load("mcpd")
    yield module
    for sender in module._senders.values():
        sender.flush(3)
