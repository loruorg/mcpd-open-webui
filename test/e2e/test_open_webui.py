import json
import os
import time

import pytest
from conftest import call, until
from stub import Refusing


def test_two_turns_of_a_chat(webui):
    chat, first = webui.ask("case:plain hello")
    webui.ask("case:plain again", chat=chat, parent=first)
    one, two = webui.runs(2)
    for run in (one, two):
        assert (run.root["name"], run.root["status"]) == ("chat", "ok")
        assert run.root["output"].strip() == "Hello from the stub."
        assert run.root["correlation"]["thread_id"] == chat
        assert run.root["correlation"]["user_id"].startswith("sha256:")
        (answer,) = run.named("model_call")
        assert answer["model"] == "stub-1"
        assert answer["usage"]["input_tokens"] == 1000
        assert answer["usage"]["input_details"]["cache_read"] == 600
        assert answer["usage"]["output_details"]["reasoning"] == 8
        assert answer["finish_reason"] == "stop"
        assert answer["time_to_first_token_ms"] > 0
        assert answer["output"]["content"].strip() == "Hello from the stub."
        for private in ("Mia Muster", "mia@example.com", webui.token):
            assert private not in run.text
    assert one.root["input"] == "case:plain hello"
    asked = [
        message["content"] for message in two.named("model_call")[0]["input"] if message["role"] == "user"
    ]
    assert asked == ["case:plain hello", "case:plain again"]


def test_tools(webui):
    webui.ask("case:tools please", tool_ids=["desk"])
    (run,) = webui.runs()
    first, second = sorted(run.named("model_call"), key=lambda span: span["start_time"])
    assert first["finish_reason"] == "tool_calls"
    (order,), (weather,) = run.named("get_order"), run.named("get_weather")
    assert order["input"] == {"number": 7}
    assert order["output"]["status"] == "sent on Friday"
    assert weather["status"] == "error"
    assert "the weather service is down" in weather["error"]["message"]
    assert first["end_time"] <= order["start_time"] < order["end_time"] <= second["start_time"]
    assert second["output"]["content"].strip() == "Done with 2 results."
    assert run.root["status"] == "ok"


def test_a_stopped_answer(webui, model):
    chat, _ = webui.ask("case:slow count", wait=False)
    assert until(lambda: any("case:slow count" in json.dumps(asked) for asked in model.seen))
    time.sleep(2)
    webui.stop(chat)
    (run,) = webui.runs()
    assert run.root["status"] == "cancelled"
    (answer,) = run.named("model_call")
    assert answer["status"] == "cancelled"
    assert answer["output"]["content"].startswith("one two")


def test_a_refused_call(webui):
    webui.ask("case:refused now", wait=False)
    (run,) = webui.runs()
    assert run.root["status"] == "error"
    assert "the stub refused this" in run.root["error"]["message"]


def test_two_chats_at_once(webui):
    chats = [webui.ask(f"case:tools {number}", tool_ids=["desk"], wait=False)[0] for number in range(3)]
    runs = webui.runs(3)
    assert sorted(run.root["correlation"]["thread_id"] for run in runs) == sorted(chats)
    assert all(len(run.spans) == 5 for run in runs)


@pytest.mark.parametrize("stream", [True, False])
def test_the_api(webui, stream):
    body = {"model": "stub-1", "stream": stream, "messages": [{"role": "user", "content": "case:plain api"}]}
    assert "Hello" in json.dumps(webui.api("chat/completions", body))
    (run,) = webui.runs()
    assert run.root["status"] == "ok"
    assert run.root["attributes"]["open_webui.interface"] == "api"
    (answer,) = run.named("model_call")
    assert answer["output"]["content"].strip() == "Hello from the stub."
    assert answer["usage"]["output_tokens"] == 40


def test_a_thumb(webui):
    chat, answer = webui.ask("case:plain rate me")
    (run,) = webui.runs()
    meta = {"model_id": "stub-1", "chat_id": chat, "message_id": answer}
    data = {"rating": -1, "model_id": "stub-1", "reason": "not_accurate", "comment": "Wrong day"}
    webui.api("v1/evaluations/feedback", {"type": "rating", "data": data, "meta": meta})

    def thumbs():
        return webui.run(run.trace["trace_id"]).detail.get("feedback")

    (thumb,) = until(thumbs) or [None]
    assert thumb, webui.log()[-3000:]
    assert (thumb["kind"], thumb["value"]) == ("thumbs", "down")
    assert thumb["comment"] == "not_accurate: Wrong day"


def test_without_content(webui):
    webui.record(webui.project, content=False)
    webui.ask("case:tools private words", tool_ids=["desk"])
    (run,) = webui.runs()
    for private in ("private words", "Ghent", "Friday", "Done with", "weather service"):
        assert private not in run.text
    assert len(run.named("model_call")) == 2
    assert run.named("get_weather")[0]["status"] == "error"


def test_a_dead_mcpd(webui):
    webui.record(webui.project, endpoint="http://127.0.0.1:9")
    started = time.monotonic()
    for number in range(3):
        webui.ask(f"case:plain {number}")
    print("three answers took", time.monotonic() - started)
    time.sleep(3)
    lines = [line for line in webui.log().splitlines() if "no answer from http://127.0.0.1:9" in line]
    assert len(lines) == 1, lines


def test_a_wrong_key(webui):
    mcpd = Refusing()
    webui.record(webui.project, endpoint=mcpd.url, api_key="wrong-key-of-the-test")
    webui.ask("case:plain one")
    assert until(lambda: mcpd.requests)
    webui.ask("case:plain two")
    time.sleep(2)
    lines = [line for line in webui.log().splitlines() if f"{mcpd.url} refused the key" in line]
    assert len(lines) == 1, lines
    assert "wrong-key-of-the-test" not in webui.log()


@pytest.mark.skipif("MCPD_TEST_LOCKED_ENDPOINT" not in os.environ, reason="needs an mcpd with an ingest key")
def test_a_real_mcpd_with_a_key(webui):
    locked = os.environ["MCPD_TEST_LOCKED_ENDPOINT"]
    webui.record(webui.project, endpoint=locked, api_key="right-key-of-the-test")
    webui.ask("case:plain hello")
    assert until(lambda: call(f"{locked}/v1/api/traces?project={webui.project}")["traces"])


def test_a_file_in_the_chat(webui):
    """In Legacy mode Open WebUI looks the file up. In Native mode the model reads it with a tool."""
    boundary = "----mcpd"
    text = "We ship each order on Friday. " * 5
    disposition = 'Content-Disposition: form-data; name="file"; filename="faq.txt"'
    body = f"--{boundary}\r\n{disposition}\r\nContent-Type: text/plain\r\n\r\n{text}\r\n--{boundary}--\r\n"
    import urllib.request

    headers = {
        "authorization": f"Bearer {webui.token}",
        "content-type": f"multipart/form-data; boundary={boundary}",
    }
    request = urllib.request.Request(f"{webui.url}/api/v1/files/?process=true", body.encode(), headers)
    with urllib.request.urlopen(request, timeout=60) as response:
        file = json.load(response)
    assert until(lambda: webui.api(f"v1/files/{file['id']}/process/status").get("status") == "completed", 30)
    item = {"type": "file", "id": file["id"], "name": "faq.txt", "file": file, "status": "uploaded"}
    webui.ask("case:plain when do you ship?", files=[item], params={"function_calling": "legacy"})
    (run,) = webui.runs()
    print([span["name"] for span in run.spans])
    (found,) = run.named("retrieval")
    assert "Friday" in json.dumps(found["output"])


def test_import_from_url(webui):
    """The addresses of the README, with GitHub's page for the file."""
    for name, kind in (("mcpd", "Filter"), ("mcpd_feedback", "Event")):
        url = f"https://github.com/loruorg/mcpd-open-webui/blob/main/functions/{name}.py"
        found = webui.api("v1/functions/load/url", {"url": url})
        assert found["name"] == name
        assert f"class {kind}:" in found["content"]


def test_the_log_has_no_faults(webui):
    assert "a step was not recorded" not in webui.log()
