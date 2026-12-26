import asyncio
import json
import logging

import httpx
import pytest

from ltp.notify import Command, Reply, TelegramBot, parse_text_command

PARENT = 111


class Recorder:
    def __init__(self, updates=None):
        self.calls: list[tuple[str, dict]] = []
        self.updates = updates or []

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content or b"{}")
        self.calls.append((method, body))
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": self.updates})
        return httpx.Response(200, json={"ok": True, "result": {}})


def _bot(rec, offset_box=None):
    box = offset_box if offset_box is not None else {}
    client = httpx.AsyncClient(transport=httpx.MockTransport(rec.handler))
    return TelegramBot("T", frozenset({PARENT}), client,
                       get_offset=lambda: box.get("o"), set_offset=lambda o: box.update(o=o))


def _msg(uid, text, chat=None, update_id=1):
    return {"update_id": update_id,
            "message": {"from": {"id": uid}, "chat": {"id": chat or uid}, "text": text}}


async def test_send_includes_inline_keyboard():
    rec = Recorder()
    await _bot(rec).send("hello", [[("+10", "add:10")]])
    method, body = rec.calls[0]
    assert method == "sendMessage" and body["chat_id"] == PARENT
    assert body["reply_markup"]["inline_keyboard"][0][0] == {"text": "+10", "callback_data": "add:10"}


def test_parse_text_command():
    assert parse_text_command("/add 15") == ("add", "15")
    assert parse_text_command("/Status@my_bot") == ("status", "")
    assert parse_text_command("hi") == ("", "hi")


async def test_text_and_callback_commands_reach_handler_and_offset_advances():
    rec = Recorder([_msg(PARENT, "/add 15", update_id=7),
                    {"update_id": 8, "callback_query": {
                        "id": "cq", "from": {"id": PARENT}, "data": "add:10",
                        "message": {"chat": {"id": PARENT}}}}])
    box = {}
    seen = []

    async def handler(cmd: Command):
        seen.append((cmd.name, cmd.arg))
        return Reply("ok")

    n = await _bot(rec, box).poll_once(handler)
    assert n == 2
    assert seen == [("add", "15"), ("add", "10")]
    assert box["o"] == 9
    assert ("answerCallbackQuery", {"callback_query_id": "cq"}) in rec.calls


async def test_unauthorized_senders_ignored():
    rec = Recorder([_msg(999, "/off", update_id=1),
                    _msg(999, "/off", chat=PARENT, update_id=2),     # stranger in parent's chat id
                    _msg(PARENT, "/off", chat=-500, update_id=3)])   # parent in a group
    called = []

    async def handler(cmd):
        called.append(cmd)
        return None

    await _bot(rec).poll_once(handler)
    assert called == []


async def test_offset_passed_to_get_updates():
    rec = Recorder()
    await _bot(rec, {"o": 42}).poll_once(lambda c: None)
    assert rec.calls[0][1]["offset"] == 42


SECRET_TOKEN = "123456:SECRET"


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"cannot reach {request.url}", request=request)


def _secret_bot(handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return TelegramBot(SECRET_TOKEN, frozenset({PARENT}), client)


async def test_send_failure_is_logged_without_the_bot_token(caplog):
    caplog.set_level(logging.DEBUG)
    await _secret_bot(_unreachable).send("hello")
    assert f"telegram send to {PARENT} failed: ConnectError" in caplog.text
    assert "SECRET" not in caplog.text


async def test_poll_failure_is_logged_without_the_bot_token(caplog, monkeypatch):
    async def stop_instead_of_waiting(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", stop_instead_of_waiting)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(asyncio.CancelledError):
        await _secret_bot(_unreachable).poll(lambda c: None)
    assert "telegram poll error: ConnectError" in caplog.text
    assert "SECRET" not in caplog.text


async def test_api_refusal_keeps_its_description_in_the_log(caplog):
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"ok": False, "error_code": 403,
                                         "description": "Forbidden: bot was blocked by the user"})

    caplog.set_level(logging.WARNING)
    await _secret_bot(refuse).send("hello")
    assert "bot was blocked by the user" in caplog.text
    assert "SECRET" not in caplog.text
