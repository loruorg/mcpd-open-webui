import asyncio
import sys
import types
from types import SimpleNamespace

import pytest
from conftest import load


@pytest.fixture
def feedback(monkeypatch, mcpd):
    """The feedback function, with the two tables of Open WebUI that it reads."""
    store = SimpleNamespace(found=None, valves={"endpoint": mcpd.url, "project": "shop"})

    async def by_id(_id):
        return store.found

    async def valves(_id):
        assert _id == "mcpd"
        return store.valves

    tables = {
        "open_webui": {},
        "open_webui.models": {},
        "open_webui.models.feedbacks": {"Feedbacks": SimpleNamespace(get_feedback_by_id=by_id)},
        "open_webui.models.functions": {"Functions": SimpleNamespace(get_function_valves_by_id=valves)},
    }
    for name, content in tables.items():
        module = types.ModuleType(name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, name, module)
    module = load("mcpd_feedback")
    function = module.Event()

    def thumb(rating, name="feedback.created", **data):
        store.found = SimpleNamespace(
            id="f-1",
            user_id="u-1",
            updated_at=1_800_000_000,
            data={"rating": rating, **data},
            meta={"chat_id": "c-1", "message_id": "m-1"},
        )
        asyncio.run(
            function.event({"subject": {"type": "feedback", "id": "f-1"}}, __event_name__=name, __id__="x")
        )

    thumb.store = store
    return thumb


def test_a_thumb_goes_to_the_trace_of_its_answer(feedback, mcpd, function):
    feedback(1)
    feedback(-1, "feedback.updated", reason="not_accurate", comment="Wrong day")
    first, second = mcpd.feedback
    assert (first["value"], second["value"]) == ("up", "down")
    assert first["feedback_id"] == second["feedback_id"]
    assert first["trace_id"] == function.trace_of("c-1", "m-1")
    assert second["comment"] == "not_accurate: Wrong day"
    assert first["correlation"]["project"] == "shop"


def test_what_is_not_a_thumb(feedback, mcpd):
    feedback(None)
    feedback(1, "feedback.deleted")
    assert mcpd.feedback == []


def test_content_off(feedback, mcpd):
    feedback.store.valves["content"] = False
    feedback(-1, comment="private")
    assert "comment" not in mcpd.feedback[0]


def test_a_dead_mcpd_costs_one_line(feedback, mcpd, caplog):
    mcpd.close()
    feedback(1)
    feedback(1)
    assert len(caplog.records) == 1
