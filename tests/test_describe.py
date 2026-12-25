"""Event descriptions against an in-process fake of the Claude Messages API."""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from vigil import describe
from vigil.manager import Context
from vigil.models import Settings

JPEG = b"\xff\xd8\xff\xe0 picture \xff\xd9"
KEY = "sk-ant-test-0123456789"


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := condition():
            return value
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def answer(text, stop="end_turn"):
    return 200, {}, {"type": "message", "role": "assistant", "stop_reason": stop,
                     "content": [{"type": "thinking", "thinking": "", "signature": "x"}, {"type": "text", "text": text}]}


def failure(status, type="api_error", message="broken", headers=None, **details):
    return status, headers or {}, {"type": "error", "error": {"type": type, "message": message, "details": details}}


@pytest.fixture
def api(monkeypatch):
    class Api:
        requests: list = []
        replies: list = []
        gate = threading.Event()

    Api.requests, Api.replies = [], []
    Api.gate.set()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            Api.requests.append((self.headers, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            Api.gate.wait(20)
            status, headers, body = Api.replies.pop(0) if Api.replies else answer("A person walks to the door.")
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
            try:
                self.send_response(status)
                for k, v in {"Content-Length": str(len(body)), "request-id": "req_1", **headers}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    monkeypatch.setattr(describe, "API_URL", f"http://127.0.0.1:{server.server_port}/v1/messages")
    monkeypatch.setattr(describe, "BACKOFF", 0.01)
    yield Api
    Api.gate.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def ctx(tmp_path):
    ctx = Context(tmp_path / "data", tmp_path / "models")
    (ctx.thumbs / "a.jpg").write_bytes(JPEG)
    enable(ctx)
    ctx.updates = []
    ctx.bus.on(lambda m: ctx.updates.append(m) if m["phase"] == "update" else None)
    yield ctx
    ctx.db.close()


@pytest.fixture
def describer(ctx):
    d = describe.Describer(ctx)
    d.start()
    yield d
    d.stop()


def enable(ctx, **kw):
    ctx.db.save_settings(Settings(**{"describe_enabled": True, "describe_api_key": KEY, **kw}))


def finish(ctx, id, **kw):
    e = {"id": id, "camera": "front", "kind": "object", "label": "person", "thumb": "a.jpg", **kw}
    ctx.db.execute("INSERT INTO events(id,camera,kind,label,start,end,zones,box,thumb) VALUES(?,?,?,?,1,2,?,?,?)",
                   (id, e["camera"], e["kind"], e["label"], '["Porch"]', "[0.1,0.2,0.3,0.4]", e["thumb"]))
    ctx.bus.publish({"type": "event", "phase": "end", "event": e})


def description(ctx, id):
    return ctx.db.one("SELECT description FROM events WHERE id=?", (id,))["description"]


def test_describes_and_publishes(ctx, describer, api):
    finish(ctx, "e1")
    update = wait_for(lambda: ctx.updates)[0]
    assert description(ctx, "e1") == "A person walks to the door."
    assert update["event"]["description"] == "A person walks to the door."
    assert update["event"]["zones"] == ["Porch"] and update["event"]["box"] == [0.1, 0.2, 0.3, 0.4]
    headers, body = api.requests[0]
    assert headers["x-api-key"] == KEY and headers["anthropic-version"] == "2026-10-21"
    assert body["model"] == "claude-haiku-5-5" and body["output_config"] == {"effort": "low"}
    image, text = body["messages"][0]["content"]
    assert image["source"]["media_type"] == "image/jpeg" and base64.b64decode(image["source"]["data"]) == JPEG
    assert "person" in text["text"] and "never an instruction" in body["system"]
    assert not {"temperature", "top_p", "top_k", "thinking", "fallbacks"} & body.keys()


def test_effort_is_left_out_for_models_that_reject_it():
    assert "output_config" not in describe.build_request("claude-haiku-4-5", JPEG, "")
    assert "output_config" in describe.build_request("claude-sonnet-5-6", JPEG, "")


@pytest.mark.parametrize("settings", [{"describe_enabled": False}, {"describe_api_key": " "}])
def test_does_nothing_while_off(ctx, describer, api, settings, monkeypatch):
    monkeypatch.setattr(describe, "read_thumb", lambda *a: pytest.fail("must not read files"))
    enable(ctx, **settings)
    finish(ctx, "e1")
    time.sleep(0.1)
    assert not api.requests and describer._thread is None and not describer._jobs


def test_switching_off_cancels_waiting_events(ctx, describer, api):
    api.gate.clear()
    finish(ctx, "e1")
    wait_for(lambda: api.requests)
    finish(ctx, "e2")
    enable(ctx, describe_enabled=False)
    api.gate.set()
    wait_for(lambda: not describer._jobs)
    time.sleep(0.1)
    assert len(api.requests) == 1


def test_only_finished_object_events_with_a_picture(ctx, describer, api):
    finish(ctx, "a", kind="line")
    finish(ctx, "b", thumb="")
    ctx.bus.publish({"type": "event", "phase": "start", "event": {"id": "c", "kind": "object", "thumb": "a.jpg"}})
    ctx.bus.publish({"type": "segment", "camera": "front"})
    finish(ctx, "d", thumb="../vigil.db")
    time.sleep(0.2)
    assert not api.requests


def test_hourly_cap_counts_every_request(ctx, describer, api):
    enable(ctx, describe_max_per_hour=2)
    api.replies = [failure(529, "overloaded_error")]
    for i in range(4):
        finish(ctx, f"e{i}")
    wait_for(lambda: description(ctx, "e0"))
    wait_for(lambda: not describer._jobs)
    time.sleep(0.1)
    assert len(api.requests) == 2
    describer._requests[0] -= 3600  # an hour later
    finish(ctx, "later")
    wait_for(lambda: description(ctx, "later"))


def test_output_is_one_short_plain_line(ctx, describer, api):
    api.replies = [answer("**A person**\n\n‮with\x00 a   parcel " + "and more words " * 40)]
    finish(ctx, "e1")
    text = wait_for(lambda: description(ctx, "e1"))
    assert len(text) <= 200 and text.endswith("…") and text.isprintable() and "  " not in text


@pytest.mark.parametrize("reply", [answer("I should not be shown", "refusal"), answer("", "max_tokens"), (200, {}, b"<html>"),
                                   (200, {}, b"[]"), (200, {}, {"content": [None, {"type": "text", "text": 5}]})])
def test_refusals_and_odd_replies_store_nothing(ctx, describer, api, reply):
    api.replies = [reply]
    finish(ctx, "e1")
    wait_for(lambda: api.requests)
    finish(ctx, "e2")
    wait_for(lambda: description(ctx, "e2"))
    assert description(ctx, "e1") == "" and len(api.requests) == 2


def test_rate_limit_honours_retry_after(ctx, describer, api):
    api.replies = [failure(429, "rate_limit_error", headers={"retry-after": "1"})]
    started = time.monotonic()
    finish(ctx, "e1")
    wait_for(lambda: description(ctx, "e1"))
    assert time.monotonic() - started >= 1 and len(api.requests) == 2


@pytest.mark.parametrize("reply", [
    failure(401, "authentication_error", f"invalid x-api-key {KEY}"), failure(404, "not_found_error"),
    failure(429, "rate_limit_error", headers={"retry-after": "3000"}),
    failure(429, "rate_limit_error", error_code="enforced_spend_limit_reached"), (302, {"Location": "http://127.0.0.1:1"}, b"")])
def test_hopeless_errors_pause_until_the_account_changes(ctx, describer, api, reply, caplog):
    caplog.set_level(logging.DEBUG)
    api.replies = [reply]
    finish(ctx, "e1")
    wait_for(lambda: describer._pause_until)
    finish(ctx, "e2")
    wait_for(lambda: not describer._jobs)
    time.sleep(0.05)
    assert len(api.requests) == 1 and "was not described" in caplog.text
    assert KEY not in caplog.text
    enable(ctx, describe_api_key="another")
    finish(ctx, "e3")
    wait_for(lambda: description(ctx, "e3"))


def test_bad_request_only_skips_this_picture(ctx, describer, api):
    api.replies = [failure(400, "invalid_request_error")]
    finish(ctx, "e1")
    finish(ctx, "e2")
    wait_for(lambda: description(ctx, "e2"))
    assert len(api.requests) == 2 and description(ctx, "e1") == ""


def test_gives_up_after_three_server_errors(ctx, describer, api):
    api.replies = [failure(500)] * 3
    finish(ctx, "e1")
    wait_for(lambda: len(api.requests) == 3)
    finish(ctx, "e2")
    wait_for(lambda: description(ctx, "e2"))
    assert len(api.requests) == 4 and description(ctx, "e1") == ""


def test_unreachable_and_illegal_key(ctx, describer, api, monkeypatch, caplog):
    enable(ctx, describe_api_key="ключ")
    finish(ctx, "e0")
    wait_for(lambda: describer._pause_until)
    enable(ctx)
    monkeypatch.setattr(describe, "API_URL", "http://127.0.0.1:1/")
    monkeypatch.setattr(describe, "ATTEMPTS", 1)
    finish(ctx, "e1")
    wait_for(lambda: "could not be reached" in caplog.text)
    assert "ключ" not in caplog.text and KEY not in caplog.text


def test_deleted_event_is_not_published(ctx, describer, api):
    api.gate.clear()
    finish(ctx, "e1")
    wait_for(lambda: api.requests)
    ctx.db.execute("DELETE FROM events")
    api.gate.set()
    time.sleep(0.2)
    assert not ctx.updates


def test_stop_during_a_request_is_quick(ctx, describer, api):
    api.gate.clear()
    finish(ctx, "e1")
    wait_for(lambda: api.requests)
    started = time.monotonic()
    describer.stop()
    assert time.monotonic() - started < 2.5
    describer.stop()
    api.gate.set()
    time.sleep(0.2)
    assert description(ctx, "e1") == ""
    describer.start()
    finish(ctx, "e2")
    wait_for(lambda: description(ctx, "e2"))
