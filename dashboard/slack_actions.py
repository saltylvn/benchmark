"""Approve and Later buttons in Slack.

After the morning brief posts, its most urgent open items follow in the brief's
thread, one message each, with the full draft and two buttons. A press comes back
to ``/slack/actions``, signed by Slack, and goes through the same ``record_approval``
as the website. So the same people can approve, an edited draft has to be read
again, and nothing posts twice.

Off unless the bot token, channel, signing secret and ``SLACK_SEND_ENABLED=1`` are all set.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

from flask import Flask, jsonify, request

from . import auth
from .brief import MAX_ITEMS
from .portfolio import build_team_view
from .slack import SlackConnector, SlackError
from .workspace import fingerprint, overlay, stamp
from .workspace_routes import Services, outcome

#: The brief names this many items under "Needs you first"; each open one gets a card.
CARDS = MAX_ITEMS
ACTS = {"benchmark_approve": "approve", "benchmark_later": "skip"}
SIGNATURE_TOLERANCE = 300
SECTION_LIMIT = 3000
#: Cards exist only while sending is on, so this is what an approval will really do.
LIVE = {"connected": True, "sendEnabled": True}

Message = dict[str, Any]


class Refused(Exception):
    """Why this person's press did nothing. Shown only to them."""


def signed_by_slack(secret: str, timestamp: str, body: bytes, signature: str, now: float | None = None) -> bool:
    """https://docs.slack.dev/authentication/verifying-requests-from-slack/"""
    try:
        age = abs((time.time() if now is None else now) - int(timestamp))
    except ValueError:
        return False
    if age > SIGNATURE_TOLERANCE:
        return False
    expected = "v0=" + hmac.new(secret.encode(), b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.encode())


# ---------------------------------------------------------------------------
# What a card looks like


def esc(text: Any) -> str:
    """Slack's three control characters, so no name or title can ping a channel or hide a link."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _context(*parts: str) -> Message:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": " · ".join(p for p in parts if p)}]}


def _plain(text: str) -> list[Message]:
    """The exact words, never cut. Slack caps a section, so a long text takes several."""
    return [{"type": "section", "text": {"type": "plain_text", "text": text[i : i + SECTION_LIMIT], "emoji": False}} for i in range(0, len(text), SECTION_LIMIT)]


def shown(item: dict[str, Any]) -> str:
    """Identifies the words on a card, so a press only ever counts for what the person read."""
    return fingerprint(*(item.get(k) for k in ("kind", "title", "why", "to", "subject", "body", "amount", "draftVersion")))


def approved(item: dict[str, Any]) -> bool:
    """Someone already said yes, whether or not the email or invoice has gone out yet."""
    return (item.get("record") or {}).get("act") == "approve"


def _button(act: str, label: str, value: str, **more: Any) -> Message:
    return {"type": "button", "action_id": act, "text": {"type": "plain_text", "text": label[:75]}, "value": value, **more}


def card(item: dict[str, Any], day: str, link: str) -> Message:
    """One item as a Slack message: the full draft, then buttons or what was decided."""
    title = item["title"][:250]
    due = item.get("dueLabel")
    blocks: list[Message] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*{esc(title)}*"}},
        *_plain(item.get("why") or ""),
        _context(
            esc(item["kindLabel"]),
            f"Due {esc(due)}" if due and due != "Overdue" else esc(due or ""),
            f"To {esc(item['to'])}" if item.get("to") else "",
            f"${item['amount']:,.0f}" if item.get("amount") else "",
            f"<{link}|Open in Benchmark>" if link else "",
        ),
    ]
    if item["kind"] == "email" and item.get("subject"):
        blocks.append(_context(f"Subject: {esc(item['subject'])}"))
    body = item.get("body") or ""
    blocks += _plain(body)

    record = item.get("record")
    if record:
        verb = "Moved to later" if record["act"] == "skip" else "Approved" if body else "Handled"
        blocks.append(_context(f"*{verb} by {esc(record['by'])}*", esc(record.get("detail") or "")))
    if item.get("unsure"):
        blocks.append(_context(f"*This may already be in Slack.* {esc(item['unsure']['by'])} approved it and Slack gave no clear answer. Look in the channel, then settle it in Benchmark."))
    elif not approved(item):
        value = json.dumps({"id": item["id"], "day": day, "seen": item["draftVersion"], "shown": shown(item), "stamp": item.get("stamp")})
        final = " It can't be undone." if item["kind"] == "slack" else ""
        confirm = {
            "title": {"type": "plain_text", "text": "Are you sure?"},
            "text": {"type": "plain_text", "text": f"{outcome(item, LIVE, False)}{final}"[:300]},
            "confirm": {"type": "plain_text", "text": "Yes"},
            "deny": {"type": "plain_text", "text": "Not yet"},
        }
        actions = [_button("benchmark_approve", item["action"], value, style="primary", confirm=confirm)]
        if not record:
            actions.append(_button("benchmark_later", "Later", value))
        blocks.append({"type": "actions", "elements": actions})
    return {"text": esc(title), "blocks": blocks}


def closed(message: Any, note: str) -> Message:
    """The posted card without its buttons, for an item that is no longer on the list."""
    message = message if isinstance(message, dict) else {}
    kept = [b for b in message.get("blocks", []) if b.get("type") != "actions"]
    return {"text": message.get("text") or note, "blocks": [*kept, _context(esc(note))]}


# ---------------------------------------------------------------------------
# Who pressed it


def identify(connector: SlackConnector, user_id: str, env: dict[str, str]) -> dict[str, str]:
    """The Benchmark user behind a Slack id. Their email must pass the same list as sign-in."""
    try:
        person = connector.person(user_id)
    except SlackError as error:
        if error.code == "missing_scope":
            raise Refused("Benchmark can't check who you are yet. Its Slack app needs the users:read and users:read.email permissions, then a reinstall.") from error
        raise Refused("Benchmark couldn't check who you are with Slack, so nothing changed. Try again in a minute.") from error
    # In a channel shared with another company, that company controls its own people's emails.
    if not person["home"]:
        raise Refused("Only people in this Slack workspace can use these buttons.")
    if not person["email"]:
        raise Refused("Benchmark can't see a confirmed email on your Slack account, so nothing changed.")
    try:
        auth.check_allowed(person["email"], env)
    except auth.AuthError as error:
        raise Refused(str(error)) from error
    return {"name": person["name"][:80], "email": person["email"][:120], "provider": "slack", "providerLabel": "Slack"}


# ---------------------------------------------------------------------------
# Wiring


def register(app: Flask, s: Services, connector: SlackConnector, site: str, background: bool = True) -> Callable[[str], None] | None:
    """Add ``/slack/actions``. Returns what to call with the brief's ts, or None when buttons are off."""

    def later(work: Callable[..., None], *args: Any) -> None:
        # Slack waits 3 seconds for an answer, so its API calls happen after we reply.
        if background:
            threading.Thread(target=work, args=args, daemon=True).start()
        else:
            work(*args)

    def items() -> tuple[str, list[dict[str, Any]]]:
        workspace = s.workspace_for(None)
        queue = build_team_view(s.snapshot(None), s.assumptions())["queue"]
        # Stamped before the team's edits go on top, the way record_approval checks it.
        queue = [{**i, "stamp": stamp(i, workspace.day)} for i in queue]
        return workspace.day, overlay(queue, workspace.items(), s.approvals_for(workspace.day, None), {})

    def draw(item: dict[str, Any], day: str) -> Message:
        return card(item, day, f"{site}/work/items/{item['id']}" if site else "")

    def post_cards(thread_ts: str) -> None:
        try:
            day, queue = items()
            for item in [i for i in queue if i["state"] == "open" and not i["unsure"]][:CARDS]:
                message = draw(item, day)
                connector.send(message["text"], context=f"Buttons: {item['title']}", approved_by="Benchmark schedule", blocks=message["blocks"], thread_ts=thread_ts)
        except Exception:
            app.logger.exception("Could not post the Slack buttons")

    def decide(act: str, value: dict[str, Any], user_id: str, message: Any) -> tuple[Message | None, str]:
        """Do what the button says. Returns the card as it should look now, and a private note for the person."""
        user = identify(connector, user_id, s.env)
        workspace = s.workspace_for(user)
        if user["email"].lower() not in workspace.members():
            workspace.seen(user["email"], user["name"])  # so an admin can find them and set their role

        def find() -> tuple[str, dict[str, Any] | None]:
            day, queue = items()
            return day, next((i for i in queue if i["id"] == value.get("id")), None)

        day, item = find()
        if item is None or value.get("day") != day:
            note = "This is no longer on today's list."
            return closed(message, note), f"{note} Nothing changed."
        if approved(item):
            return draw(item, day), ""
        if value.get("shown") != shown(item):
            return draw(item, day), "This changed after it was posted, so nothing was recorded. Read the new version, then press again."
        record, status = s.record_approval(item["id"], act, user, "slack", value.get("seen"), value.get("stamp"))
        day, item = find()
        return draw(item, day) if item and status in (200, 409, 502) else None, "" if status == 200 else record["error"]

    def respond(act: str, value: dict[str, Any], payload: dict[str, Any]) -> None:
        user_id, place = payload["user"]["id"], payload["container"]
        try:
            message, note = decide(act, value, user_id, payload.get("message"))
        except Refused as error:
            message, note = None, str(error)
        except Exception:
            app.logger.exception("A Slack button press failed")
            message, note = None, "Something went wrong. Check it in Benchmark before you press again."
        try:
            if message:
                connector.update(place["channel_id"], place["message_ts"], message)
        except SlackError as error:
            app.logger.warning("Could not update a Slack card: %s", error)
        try:
            if note:
                connector.whisper(place["channel_id"], user_id, esc(note), place.get("thread_ts"))
        except SlackError as error:
            app.logger.warning("Could not answer a Slack button press: %s", error)

    @app.post("/slack/actions")
    def slack_actions():
        if not connector.config.interactive:
            return jsonify({"error": "Slack buttons are off."}), 503
        body = request.get_data()
        if not signed_by_slack(connector.config.signing_secret, request.headers.get("X-Slack-Request-Timestamp", ""), body, request.headers.get("X-Slack-Signature", "")):
            return jsonify({"error": "That request was not signed by Slack."}), 401
        try:
            payload = json.loads(parse_qs(body.decode())["payload"][0])
            pressed = payload["actions"][0]
            act, value = ACTS[pressed["action_id"]], json.loads(pressed["value"])
            ready = isinstance(value, dict) and payload["user"]["id"] and payload["container"]["message_ts"] and payload["container"]["channel_id"]
        except (KeyError, IndexError, TypeError, ValueError):
            ready = False
        if ready:
            later(respond, act, value, payload)
        return "", 200  # an empty 200 tells Slack the press arrived

    return (lambda ts: later(post_cards, ts)) if connector.config.interactive else None
