"""
title: mcpd feedback
author: mcpd
author_url: https://mcpd.sh/integrations/open-webui
git_url: https://github.com/loruorg/mcpd-open-webui
version: 0.1.0
license: Apache-2.0
required_open_webui_version: 0.11.3
description: Puts each thumbs up and thumbs down on the answer's trace in mcpd. It works together with the function mcpd, which records the chats, and uses its settings.
"""

import asyncio
import gzip
import hashlib
import json
import logging
import os
import urllib.error
import urllib.request
from datetime import UTC, datetime

from open_webui.models.feedbacks import Feedbacks
from open_webui.models.functions import Functions
from pydantic import BaseModel, Field

VERSION = "0.1.0"
TIMEOUT = 5.0

log = logging.getLogger(__name__)


class Event:
    class Valves(BaseModel):
        function_id: str = Field(
            default="mcpd",
            title="Id of the mcpd function",
            description="The function that records the chats. Its endpoint, key and project are used here too",
            json_schema_extra={"input": {"type": "text"}},
        )

    def __init__(self):
        self.valves = self.Valves()
        self._failed = False

    async def event(self, event, __event_name__=None, **_kwargs):
        if __event_name__ not in ("feedback.created", "feedback.updated"):
            return
        try:
            found = await Feedbacks.get_feedback_by_id((event.get("subject") or {}).get("id"))
            valves = await Functions.get_function_valves_by_id(self.valves.function_id) or {}
            record = _record(found, valves) if found else None
            if record:
                await asyncio.to_thread(_post, valves, {"feedback": [record]})
                self._failed = False
        except Exception as error:
            # One line for each outage, then silence until mcpd answers again.
            if not self._failed:
                self._failed = True
                log.warning("mcpd: a thumb was not recorded: %s: %s", type(error).__name__, error)


def _setting(valves, name, variable, default="") -> str:
    return str(valves.get(name) or os.environ.get(variable) or default).strip()


def _record(found, valves):
    data, meta = found.data or {}, found.meta or {}
    rating = data.get("rating")
    message = meta.get("message_id")
    if not message or type(rating) is not int or rating == 0:
        return None
    said = [str(data[key]).strip() for key in ("reason", "comment") if data.get(key)]
    at = datetime.fromtimestamp(found.updated_at, UTC).isoformat().replace("+00:00", "Z")
    record = {
        # The same thumb changed keeps its id, and mcpd replaces it.
        "feedback_id": _hash("open-webui-feedback", found.id),
        "trace_id": _hash("open-webui", meta.get("chat_id"), message),
        "kind": "thumbs",
        "value": "up" if rating > 0 else "down",
        "timestamp": at,
        "author_kind": "human",
        "correlation": {
            "project": _setting(valves, "project", "MCPD_PROJECT", "default"),
            "service_name": "open-webui",
            "user_id": found.user_id,
            "thread_id": str(meta.get("chat_id")),
        },
    }
    if said and valves.get("content", True):
        record["comment"] = ": ".join(said)
    return record


def _hash(*parts) -> str:
    return hashlib.sha256(":".join(str(part) for part in parts).encode()).hexdigest()[:32]


class _StayHere(urllib.request.HTTPRedirectHandler):
    """A redirect would take the key to another address."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def _post(valves, batch) -> None:
    endpoint = _setting(valves, "endpoint", "MCPD_ENDPOINT", "http://localhost:4317").rstrip("/")
    key = _setting(valves, "api_key", "MCPD_API_KEY")
    headers = {
        "content-type": "application/json",
        "content-encoding": "gzip",
        "user-agent": f"mcpd-open-webui/{VERSION}",
    }
    if key:
        headers["authorization"] = f"Bearer {key}"
    body = gzip.compress(json.dumps(batch).encode())
    request = urllib.request.Request(f"{endpoint}/v1/ingest", body, headers, method="POST")
    with urllib.request.build_opener(_StayHere).open(request, timeout=TIMEOUT) as response:
        response.read()
