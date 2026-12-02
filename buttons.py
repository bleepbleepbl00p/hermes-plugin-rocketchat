"""Tap-to-answer buttons for exec approvals and clarify questions.

Rocket.Chat renders legacy message-attachment ``actions`` on web and mobile; a ``msg_in_chat_window``
button posts its ``msg`` into the room AS THE USER who pressed it
(``client/components/message/content/attachments/default/hooks/usePerformActionMutation.ts`` calls
``chat.flows.sendMessage``). So a button is just a pre-typed reply, and every press goes through the
gateway's existing typed-reply paths, with the usual authorization:

* approvals: the bare words ``approve`` / ``session`` / ``always`` / ``deny``
  (``approval.inputs.*``; routed only while an approval is actually blocking);
* clarify: the option number (numeric picks always resolve; free text still works because the
  prompt is marked ``awaiting_text`` exactly like the base text fallback).

Bare words rather than ``/approve``: a button press calls ``sendMessage`` without
``isSlashCommandAllowed`` (``client/lib/chats/flows/sendMessage.ts``), so a slash form would only
arrive as plain text anyway, and the bare words are what the typed fallback already documents.

Rocket.Chat cannot strip attachments from an existing message (``ChatUpdateSchema`` in
``packages/rest-typings/src/v1/chat.ts`` accepts ``text`` but no ``attachments``), so a card is *retired* by posting a plain copy with a status line
and deleting the button card. Retirement happens when the user answers (button or typed), when the
gateway edits the card on timeout, and for leftovers after a restart (tracked in a small JSON file),
so stale buttons cannot inject a bare "approve" into a later conversation.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, Optional

from gateway.platforms.base import ExecApprovalPrompt, SendResult

from .helpers import _TRUE_VALUES, MAX_MESSAGE_LENGTH, _env_flag, is_valid_server_identifier

logger = logging.getLogger(__name__)

# choice (tools.approval vocabulary) -> (button label, word the press sends)
_APPROVAL_BUTTONS = {
    # Short labels: the web client renders all buttons of one attachment in a single ButtonGroup row and
    # truncates them, ignoring ``button_alignment`` (client/.../attachments/default/ActionAttachtment.tsx).
    "once": ("✅ Approve", "approve"),
    "session": ("Session", "session"),
    "always": ("Always", "always"),
    "deny": ("❌ Deny", "deny"),
}
_APPROVAL_FALLBACK_WORDS = {
    "approve", "yes", "ok", "okay", "confirm", "y", "deny", "no", "reject", "cancel", "n",
    "always", "approve always", "always approve", "session", "approve session", "session approve",
    "👍", "👎",
}
_LABEL_MAX = 70
_CARD_TTL_SECONDS = 24 * 3600
_MAX_TRACKED_CARDS = 64


def _approval_words() -> set:
    words = set(_APPROVAL_FALLBACK_WORDS)
    try:
        from gateway.run_busy import approval_input_words

        for key in ("approve", "deny", "always", "session"):
            words.update(approval_input_words(key))
    except Exception:  # pragma: no cover - older/newer Hermes layouts
        pass
    return {w.strip().lower() for w in words if w.strip()}


def _button(label: str, msg: str) -> Dict[str, Any]:
    label = label if len(label) <= _LABEL_MAX else label[: _LABEL_MAX - 1] + "…"
    return {"type": "button", "text": label, "msg": msg,
            "msg_in_chat_window": True, "msg_processing_type": "sendMessage"}


def _cards_file() -> str:
    """Per-profile state file. One gateway process can host several profiles (each loading its own
    copy of this plugin), so derive the home from this file's location (<home>/plugins/<plugin>/),
    not from process-wide HERMES_HOME; otherwise one bot's startup cleanup would retire (delete)
    another bot's live cards."""
    here = os.path.dirname(os.path.abspath(__file__))
    if os.path.basename(os.path.dirname(here)) == "plugins":
        base = os.path.dirname(os.path.dirname(here))
    else:  # pragma: no cover - unusual install layout
        from hermes_constants import get_hermes_home

        base = str(get_hermes_home())
    return os.path.join(base, "cache", "rocketchat_open_cards.json")


class ButtonsMixin:
    """Mixed in ahead of the other mixins; needs ``_api_post``, ``format_message``,
    ``_thread_target_for_reply`` and ``send`` from the adapter."""

    def _buttons_enabled(self) -> bool:
        """``platforms.rocketchat.buttons`` or ``ROCKETCHAT_BUTTONS`` (profile-scoped); default on."""
        extra = getattr(getattr(self, "config", None), "extra", None) or {}
        if "buttons" in extra:
            return str(extra["buttons"]).strip().lower() in _TRUE_VALUES
        return _env_flag("ROCKETCHAT_BUTTONS", default=True)

    # ── card bookkeeping ───────────────────────────────────────────────
    def _cards(self) -> Dict[str, Dict[str, Any]]:
        cards = getattr(self, "_open_cards", None)
        if cards is None:
            cards = {}
            try:
                with open(_cards_file(), encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    cards = {k: v for k, v in loaded.items() if isinstance(v, dict)}
            except FileNotFoundError:
                pass
            except Exception:
                logger.debug("Rocket.Chat buttons: could not read card file", exc_info=True)
            self._open_cards = cards
        return cards

    def _save_cards(self) -> None:
        cards = self._cards()
        now = time.time()
        for mid in [m for m, c in cards.items() if now - float(c.get("ts", 0)) > _CARD_TTL_SECONDS]:
            cards.pop(mid, None)
        while len(cards) > _MAX_TRACKED_CARDS:
            cards.pop(next(iter(cards)))
        path = _cards_file()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(cards, fh)
            os.replace(tmp, path)
        except Exception:
            logger.debug("Rocket.Chat buttons: could not write card file", exc_info=True)

    async def _post_card(self, chat_id: str, text: str, buttons: list, metadata: Optional[dict],
                         *, kind: str, align: str = "horizontal", clarify_id: Optional[str] = None,
                         n_choices: int = 0) -> SendResult:
        formatted = self.format_message(text)
        if len(formatted) > MAX_MESSAGE_LENGTH - 200:
            return SendResult(success=False, error="card text too long for one message")
        tmid = await self._thread_target_for_reply(chat_id, None, metadata)
        if align == "vertical":
            # ActionAttachtment.tsx ignores button_alignment and squeezes one attachment's buttons into a
            # single truncated row; one attachment per button gives each option its own line.
            attachments = [{"button_alignment": "vertical", "actions": [b]} for b in buttons]
        else:
            attachments = [{"button_alignment": align, "actions": buttons}]
        payload: Dict[str, Any] = {
            "roomId": chat_id,
            "text": formatted,
            "attachments": attachments,
        }
        if tmid:
            payload["tmid"] = tmid
        data = await self._api_post("chat.postMessage", payload)
        msg = data.get("message") if isinstance(data, dict) else None
        if (not isinstance(data, dict) or data.get("success") is not True or not isinstance(msg, dict)
                or not is_valid_server_identifier(msg.get("_id")) or msg.get("rid") != chat_id):
            return SendResult(success=False, error="Failed to post button card")
        self._cards()[msg["_id"]] = {"room": chat_id, "text": formatted, "tmid": tmid, "kind": kind,
                                     "clarify_id": clarify_id, "n_choices": n_choices, "ts": time.time()}
        self._save_cards()
        return SendResult(success=True, message_id=msg["_id"])

    async def _retire_card(self, message_id: str, status: str) -> Optional[str]:
        """Replace a button card with a plain copy + status line; returns the new message id."""
        card = self._cards().pop(message_id, None)
        if card is None:
            return None
        self._save_cards()
        room = card.get("room")
        new_id = None
        try:
            payload: Dict[str, Any] = {"roomId": room, "text": f"{card.get('text', '')}\n\n_{status}_"}
            if card.get("tmid"):
                payload["tmid"] = card["tmid"]
            data = await self._api_post("chat.postMessage", payload)
            msg = data.get("message") if isinstance(data, dict) else None
            if isinstance(msg, dict) and data.get("success") is True:
                new_id = msg.get("_id")
        except Exception:
            logger.debug("Rocket.Chat buttons: retire repost failed", exc_info=True)
        try:
            await self._api_post("chat.delete", {"roomId": room, "msgId": message_id})
        except Exception:
            logger.debug("Rocket.Chat buttons: retire delete failed", exc_info=True)
        return new_id

    async def _retire_room_cards(self, chat_id: str, kind: str, status: str) -> None:
        for mid in [m for m, c in list(self._cards().items()) if c.get("room") == chat_id and c.get("kind") == kind]:
            await self._retire_card(mid, status)

    async def _retire_leftover_cards(self) -> None:
        """Run once after (re)connect: cards from a previous gateway run can no longer be answered."""
        if getattr(self, "_leftover_cards_retired", False):
            return
        self._leftover_cards_retired = True
        for mid in list(self._cards()):
            await self._retire_card(mid, "Expired: the gateway restarted before this was answered.")

    # ── gateway hooks ──────────────────────────────────────────────────
    async def _send_exec_approval_prompt(self, prompt: ExecApprovalPrompt) -> SendResult:
        if not self._buttons_enabled():
            return SendResult(success=False, error="Not supported")
        rows = [(c, _APPROVAL_BUTTONS[c]) for c in prompt.choices if c in _APPROVAL_BUTTONS]
        words = " / ".join(f"`{w}`" for _, (_, w) in rows)
        text = f"{prompt.text}\n\nTap a button, or reply {words}."
        buttons = [_button(label, word) for _, (label, word) in rows]
        return await self._post_card(prompt.chat_id, text, buttons, prompt.metadata, kind="approval")

    async def send_clarify(self, chat_id: str, question: str, choices: Optional[list], clarify_id: str,
                           session_key: str, metadata: Optional[dict] = None) -> SendResult:
        multi = False
        if choices:
            try:
                from tools.clarify_gateway import get_pending

                multi = bool(getattr(get_pending(clarify_id), "multi_select", False))
            except Exception:
                multi = False
        if not (self._buttons_enabled() and choices) or multi:
            return await super().send_clarify(chat_id, question, choices, clarify_id, session_key, metadata)
        from agent.i18n import t
        from tools.clarify_gateway import mark_awaiting_text

        numbered = [t("gateway.clarify.option_line", index=i, choice=c) for i, c in enumerate(choices, start=1)]
        text = "\n".join([t("gateway.clarify.question", question=question), "", *numbered, "",
                          t("gateway.clarify.hint_single")])
        buttons = [_button(f"{i}. {c}", str(i)) for i, c in enumerate(choices, start=1)]
        result = await self._post_card(chat_id, text, buttons, metadata, kind="clarify",
                                       align="vertical", clarify_id=clarify_id, n_choices=len(choices))
        if not result.success:
            return await super().send_clarify(chat_id, question, choices, clarify_id, session_key, metadata)
        mark_awaiting_text(clarify_id)  # same as the base text fallback: free text is still accepted
        return result

    async def retire_clarify_card(self, clarify_id: str, notice: str) -> None:
        for mid in [m for m, c in list(self._cards().items()) if c.get("clarify_id") == clarify_id]:
            await self._retire_card(mid, notice or "Expired.")

    async def _maybe_edit_card(self, message_id: str, content: str) -> Optional[SendResult]:
        """Called first by ``edit_message``: the gateway rewrites a card in place on timeout, and RC
        can't drop its buttons that way, so re-post it without them. None = not a card."""
        card = self._cards().get(message_id)
        if card is None:
            return None
        card["text"] = self.format_message(content)
        new_id = await self._retire_card(message_id, "Expired: no answer in time, nothing was run.")
        return SendResult(success=bool(new_id), message_id=new_id or message_id)

    async def handle_message(self, event) -> None:
        """Retire the room's open cards once the user answers them (button press or typed reply)."""
        try:
            chat_id = getattr(getattr(event, "source", None), "chat_id", None)
            text = (getattr(event, "text", "") or "").strip()
            if chat_id and text and any(c.get("room") == chat_id for c in self._cards().values()):
                low = text.lower()
                if low in _approval_words():
                    await self._retire_room_cards(chat_id, "approval", f"Answered: {text}")
                if not low.startswith("/"):
                    for mid, c in list(self._cards().items()):
                        if c.get("room") != chat_id or c.get("kind") != "clarify":
                            continue
                        n = int(c.get("n_choices") or 0)
                        if low.isdigit() and n and not 1 <= int(low) <= n:
                            continue  # out-of-range pick: the clarify stays armed, keep the buttons
                        await self._retire_card(mid, f"Answered: {text[:200]}")
        except Exception:
            logger.debug("Rocket.Chat buttons: card retirement failed", exc_info=True)
        await super().handle_message(event)
