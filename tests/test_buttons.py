"""Tap-to-answer buttons (buttons.py): approval/clarify cards, retirement, fallbacks."""

from __future__ import annotations

import json

import pytest

from gateway.platforms.base import ExecApprovalPrompt
from tests.harness import make_adapter


class _FakeRC:
    def __init__(self):
        self.calls = []
        self.n = 0

    async def post(self, path, payload):
        self.calls.append((path, json.loads(json.dumps(payload))))
        if path == "chat.postMessage":
            self.n += 1
            return {"success": True, "message": {"_id": f"m{self.n}", "rid": payload["roomId"]}}
        return {"success": True}


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    a = make_adapter()
    monkeypatch.setattr(_buttons_module(), "_cards_file", lambda: str(tmp_path / "cards.json"))
    fake = _FakeRC()
    a._api_post = fake.post
    a._open_cards = {}
    a._fake = fake
    return a


def _buttons_module():
    import importlib

    return importlib.import_module(make_adapter().__class__.__module__.rsplit(".", 1)[0] + ".buttons")


def _prompt(actions, chat="room1"):
    return ExecApprovalPrompt(chat_id=chat, session_key="s", text="⚠️ Command needs approval\n```\nrm -rf /tmp/x\n```",
                              actions=actions, command="rm -rf /tmp/x", description="d", smart_denied=False)


FULL = [("Approve once", "once", "primary"), ("Session", "session", ""), ("Always", "always", ""), ("Deny", "deny", "danger")]


def test_adapter_reports_native_approval_buttons():
    assert type(make_adapter()).supports_exec_approval_buttons() is True


@pytest.mark.asyncio
async def test_approval_card_sends_bare_words_no_slash(adapter):
    r = await adapter._send_exec_approval_prompt(_prompt(FULL))
    assert r.success and r.message_id == "m1"
    path, payload = adapter._fake.calls[0]
    assert path == "chat.postMessage"
    acts = payload["attachments"][0]["actions"]
    assert [a["msg"] for a in acts] == ["approve", "session", "always", "deny"]
    assert all(a["msg_in_chat_window"] is True and a["type"] == "button" for a in acts)
    assert not any(a["msg"].startswith("/") for a in acts)
    assert "rm -rf /tmp/x" in payload["text"]
    assert adapter._open_cards["m1"]["kind"] == "approval"


@pytest.mark.asyncio
async def test_deny_only_card_offers_no_approve(adapter):
    await adapter._send_exec_approval_prompt(_prompt([("Deny", "deny", "danger")]))
    payload = adapter._fake.calls[0][1]
    assert [a["msg"] for a in payload["attachments"][0]["actions"]] == ["deny"]
    assert "`approve`" not in payload["text"]


@pytest.mark.asyncio
async def test_buttons_can_be_disabled(adapter, monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_BUTTONS", "false")
    r = await adapter._send_exec_approval_prompt(_prompt(FULL))
    assert r.success is False and adapter._fake.calls == []


@pytest.mark.asyncio
async def test_answer_retires_card_repost_then_delete(adapter):
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource

    await adapter._send_exec_approval_prompt(_prompt(FULL))
    called = {}

    async def base_handle(self, event):
        called["yes"] = True
    import gateway.platforms.base as base
    orig = base.BasePlatformAdapter.handle_message
    base.BasePlatformAdapter.handle_message = base_handle
    try:
        src = SessionSource(platform=adapter.platform, chat_id="room1", user_id="u1")
        await adapter.handle_message(MessageEvent(text="approve", source=src))
    finally:
        base.BasePlatformAdapter.handle_message = orig
    assert called.get("yes")  # the message still reaches the gateway
    paths = [p for p, _ in adapter._fake.calls]
    assert paths == ["chat.postMessage", "chat.postMessage", "chat.delete"]
    repost = adapter._fake.calls[1][1]
    assert "attachments" not in repost and "Answered: approve" in repost["text"]
    assert adapter._fake.calls[2][1] == {"roomId": "room1", "msgId": "m1"}
    assert adapter._open_cards == {}


@pytest.mark.asyncio
async def test_unrelated_text_keeps_approval_card(adapter):
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource
    import gateway.platforms.base as base

    await adapter._send_exec_approval_prompt(_prompt(FULL))
    orig = base.BasePlatformAdapter.handle_message

    async def noop(self, event):
        return None
    base.BasePlatformAdapter.handle_message = noop
    try:
        await adapter.handle_message(MessageEvent(text="what does this do?", source=SessionSource(
            platform=adapter.platform, chat_id="room1", user_id="u1")))
    finally:
        base.BasePlatformAdapter.handle_message = orig
    assert "m1" in adapter._open_cards


@pytest.mark.asyncio
async def test_timeout_edit_reposts_without_buttons(adapter):
    await adapter._send_exec_approval_prompt(_prompt(FULL))
    r = await adapter.edit_message("room1", "m1", "⏱ No answer in 5m — the command was not run.")
    assert r.success and r.message_id == "m2"
    repost = adapter._fake.calls[1][1]
    assert "attachments" not in repost and "not run" in repost["text"]
    assert adapter._fake.calls[2][0] == "chat.delete"


@pytest.mark.asyncio
async def test_non_card_edit_uses_chat_update(adapter):
    async def fake_post(path, payload):
        return {"success": True, "message": {"_id": payload.get("msgId"), "rid": payload["roomId"]}}
    adapter._api_post = fake_post
    r = await adapter.edit_message("room1", "other", "hello")
    assert r.success and r.message_id == "other"


@pytest.mark.asyncio
async def test_clarify_single_select_buttons_send_numbers(adapter, monkeypatch):
    import tools.clarify_gateway as cg
    marked = []
    monkeypatch.setattr(cg, "mark_awaiting_text", lambda cid: marked.append(cid) or True)
    monkeypatch.setattr(cg, "get_pending", lambda cid: type("E", (), {"multi_select": False})())
    r = await adapter.send_clarify("room1", "Which?", ["Apply", "Leave it"], "c1", "s")
    assert r.success
    # Pins a web-client quirk: ActionAttachtment.tsx ignores button_alignment, so each option gets
    # its own attachment (= its own row) instead of one truncated row.
    atts = adapter._fake.calls[0][1]["attachments"]
    assert len(atts) == 2 and all(len(at["actions"]) == 1 for at in atts)  # one row per option
    assert [at["actions"][0]["msg"] for at in atts] == ["1", "2"]
    assert atts[0]["actions"][0]["text"] == "1. Apply"
    assert marked == ["c1"]
    await adapter.retire_clarify_card("c1", "Expired.")
    assert adapter._open_cards == {}


@pytest.mark.asyncio
async def test_clarify_multi_select_falls_back_to_text(adapter, monkeypatch):
    import tools.clarify_gateway as cg
    monkeypatch.setattr(cg, "get_pending", lambda cid: type("E", (), {"multi_select": True})())
    monkeypatch.setattr(cg, "mark_awaiting_text", lambda cid: True)
    sent = []

    async def fake_send(chat_id, content, reply_to=None, metadata=None):
        sent.append(content)
        from gateway.platforms.base import SendResult
        return SendResult(success=True, message_id="t1")
    adapter.send = fake_send
    await adapter.send_clarify("room1", "Pick", ["a", "b"], "c2", "s")
    assert sent and all(p != "chat.postMessage" for p, _ in adapter._fake.calls)


@pytest.mark.asyncio
async def test_leftover_cards_retired_after_restart(adapter):
    await adapter._send_exec_approval_prompt(_prompt(FULL))
    fresh = make_adapter()
    fake = _FakeRC()
    fresh._api_post = fake.post
    await fresh._retire_leftover_cards()
    assert [p for p, _ in fake.calls] == ["chat.postMessage", "chat.delete"]
    assert "restarted" in fake.calls[0][1]["text"]
    await fresh._retire_leftover_cards()  # idempotent
    assert len(fake.calls) == 2


@pytest.mark.asyncio
async def test_approval_labels_short_enough_for_one_web_row(adapter):
    await adapter._send_exec_approval_prompt(_prompt(FULL))
    acts = adapter._fake.calls[0][1]["attachments"][0]["actions"]
    assert len(adapter._fake.calls[0][1]["attachments"]) == 1
    assert all(len(a["text"]) <= 10 for a in acts)


def test_state_file_is_per_profile():
    import os

    mod = _buttons_module()
    path = mod._cards_file()
    plugin_dir = os.path.dirname(os.path.abspath(mod.__file__))
    assert path.endswith("rocketchat_open_cards.json")
    assert not path.startswith(plugin_dir)  # lives in the owning home's cache/, not in the plugin


@pytest.mark.asyncio
async def test_buttons_can_be_disabled_in_config_extra(adapter):
    adapter.config.extra["buttons"] = False
    r = await adapter._send_exec_approval_prompt(_prompt(FULL))
    assert r.success is False and adapter._fake.calls == []

