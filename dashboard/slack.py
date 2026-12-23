"""Slack connection for the dashboard.

Two ways to connect, picked from the environment:

* ``SLACK_BOT_TOKEN`` (xoxb-...) plus ``SLACK_CHANNEL`` (a channel id the bot is in).
  Status uses ``auth.test``; sending uses ``chat.postMessage``.
* ``SLACK_WEBHOOK_URL``, an incoming webhook bound to one channel.

Nothing is posted unless ``SLACK_SEND_ENABLED=1`` *and* a PM presses
"Approve & send" on the dashboard. Otherwise the send is a dry run that shows
the exact payload Slack would receive. The agents never call this module.

With the bot token and ``SLACK_SIGNING_SECRET``, the morning brief also carries
Approve and Later buttons (see slack_actions.py).
"""

from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from socket import gaierror
from typing import Any
from collections.abc import Callable

API = "https://slack.com/api"
TIMEOUT_SECONDS = 8
KEEP_AUDIT = 200

Opener = Callable[[urllib.request.Request], Any]


def _default_opener(request: urllib.request.Request) -> Any:
    return urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS)  # noqa: S310 - fixed Slack hosts


@dataclass
class SlackConfig:
    bot_token: str = ""
    channel: str = ""
    webhook_url: str = ""
    send_enabled: bool = False
    signing_secret: str = ""

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> SlackConfig:
        env = dict(os.environ if env is None else env)
        return cls(
            bot_token=env.get("SLACK_BOT_TOKEN", "").strip(),
            channel=env.get("SLACK_CHANNEL", "").strip(),
            webhook_url=env.get("SLACK_WEBHOOK_URL", "").strip(),
            send_enabled=env.get("SLACK_SEND_ENABLED", "").strip() == "1",
            signing_secret=env.get("SLACK_SIGNING_SECRET", "").strip(),
        )

    @property
    def mode(self) -> str:
        if self.bot_token:
            return "bot"
        if self.webhook_url:
            return "webhook"
        return "none"

    @property
    def interactive(self) -> bool:
        """Buttons need a bot to post and update cards, and the secret that proves a press came from Slack."""
        return bool(self.bot_token and self.channel and self.signing_secret and self.send_enabled)


def _sections(text: str, limit: int = 2900) -> list[str]:
    """Slack refuses a section over 3,000 characters, which a brief for about 35 jobs passes. Split between lines."""
    parts = [""]
    for line in text.split("\n"):
        while len(line) > limit:
            parts.append(line[:limit])
            line = line[limit:]
        if len(parts[-1]) + len(line) + 1 > limit and parts[-1].strip():
            parts.append("")
        parts[-1] = f"{parts[-1]}\n{line}" if parts[-1] else line
    return [p for p in parts if p.strip()] or [text]


@dataclass
class SlackConnector:
    config: SlackConfig
    opener: Opener = _default_opener
    audit: list[dict[str, Any]] = field(default_factory=list)
    on_record: Callable[[dict[str, Any]], None] | None = None
    #: Seconds to reuse a Slack status check, so page loads don't each call auth.test.
    status_ttl: float = 60.0
    clock: Callable[[], float] = time.monotonic
    _status_cache: tuple[float, dict[str, Any]] | None = field(default=None, repr=False)
    _team: str | None = field(default=None, repr=False)

    def _log(self, record: dict[str, Any]) -> None:
        self.audit.append(record)
        del self.audit[:-KEEP_AUDIT]
        if self.on_record:
            self.on_record(record)

    # -- status ------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        now = self.clock()
        if self._status_cache and now - self._status_cache[0] < self.status_ttl:
            return dict(self._status_cache[1])
        result = self._status()
        self._status_cache = (now, result)
        return dict(result)

    def _status(self) -> dict[str, Any]:
        cfg = self.config
        base = {
            "mode": cfg.mode,
            "sendEnabled": cfg.send_enabled,
            "channel": cfg.channel or None,
        }
        if cfg.mode == "none":
            return {**base, "connected": False, "detail": "Not connected. Set SLACK_BOT_TOKEN + SLACK_CHANNEL, or SLACK_WEBHOOK_URL."}
        if cfg.mode == "webhook":
            if not cfg.webhook_url.startswith("https://hooks.slack.com/"):
                return {**base, "connected": False, "detail": "SLACK_WEBHOOK_URL must start with https://hooks.slack.com/."}
            return {**base, "connected": True, "detail": "Incoming webhook configured. Slack offers no read-only check for webhooks."}
        try:
            data = self._api("auth.test", {})
        except SlackError as error:
            # Only Slack's own error code is shown, never the raw exception text.
            why = f"Slack auth.test failed: {error.code}" if error.code else "Could not reach Slack."
            return {**base, "connected": False, "detail": why}
        if not cfg.channel:
            return {**base, "connected": False, "team": data.get("team"), "detail": "Token works. Set SLACK_CHANNEL to the channel id the bot should post in."}
        return {
            **base,
            "connected": True,
            "team": data.get("team"),
            "botUser": data.get("user"),
            "detail": f"auth.test ok for workspace {data.get('team')} as {data.get('user')}.",
        }

    # -- send --------------------------------------------------------------

    def build_payload(self, text: str, context: str, approved_by: str) -> dict[str, Any]:
        return {
            "text": text,
            "blocks": [
                *({"type": "section", "text": {"type": "mrkdwn", "text": part}} for part in _sections(text)),
                {
                    "type": "context",
                    "elements": [
                        {"type": "mrkdwn", "text": f"Benchmark · {context} · approved by {approved_by}"}
                    ],
                },
            ],
        }

    def preview(self, text: str, *, context: str, approved_by: str) -> dict[str, Any]:
        """What would be sent, without touching Slack or the team's log. Used for demo visitors, whose drafts are private."""
        return {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "context": context,
            "approvedBy": approved_by,
            "mode": "demo",
            "payload": self.build_payload(text, context, approved_by),
            "result": "dry-run",
            "detail": "Demo preview. Sign in with a company account to send.",
        }

    def send(
        self,
        text: str,
        *,
        context: str,
        approved_by: str,
        blocks: list[dict[str, Any]] | None = None,
        thread_ts: str | None = None,
    ) -> dict[str, Any]:
        payload = {"text": text, "blocks": blocks} if blocks else self.build_payload(text, context, approved_by)
        if thread_ts:
            payload["thread_ts"] = thread_ts
        record: dict[str, Any] = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "context": context,
            "approvedBy": approved_by,
            "mode": self.config.mode,
            "payload": payload,
        }
        if self.config.mode == "none" or not self.config.send_enabled:
            reason = "Slack is not connected" if self.config.mode == "none" else "SLACK_SEND_ENABLED is not 1"
            record.update(result="dry-run", detail=f"Dry run: {reason}. This is the exact payload Slack would receive.")
            self._log(record)
            return record
        try:
            if self.config.mode == "bot":
                if not self.config.channel:
                    raise SlackError("SLACK_CHANNEL is not set.")
                data = self._api("chat.postMessage", {"channel": self.config.channel, **payload})
                record.update(result="sent", detail=f"Posted to {data.get('channel')} at ts {data.get('ts')}.", ts=data.get("ts"))
            else:
                self._webhook(payload)
                record.update(result="sent", detail="Posted through the incoming webhook.")
        except SlackError as error:
            record.update(result="error", detail=str(error), unsure=error.unsure)
        self._log(record)
        return record

    # -- buttons -----------------------------------------------------------

    def update(self, channel: str, ts: str, message: dict[str, Any]) -> None:
        """Redraw a message this bot posted."""
        self._api("chat.update", {"channel": channel, "ts": ts, **message})

    def whisper(self, channel: str, user_id: str, text: str, thread_ts: str | None = None) -> None:
        """Say something only one person can see."""
        self._api("chat.postEphemeral", {"channel": channel, "user": user_id, "text": text, **({"thread_ts": thread_ts} if thread_ts else {})})

    def person(self, user_id: str) -> dict[str, Any]:
        """Name and confirmed email behind a Slack id. ``home`` is False for bots, removed people and other companies."""
        if self._team is None:
            self._team = self._api("auth.test", {}).get("team_id") or ""
        user = self._api("users.info", {"user": user_id}, form=True)["user"]
        profile = user.get("profile") or {}
        email = "" if user.get("is_email_confirmed") is False else (profile.get("email") or "").strip()
        outside = user.get("deleted") or user.get("is_bot") or user.get("is_stranger") or not self._team or user.get("team_id") != self._team
        return {"name": (user.get("real_name") or profile.get("real_name") or user.get("name") or email).strip(), "email": email, "home": not outside}

    # -- transport ---------------------------------------------------------

    def _api(self, method: str, body: dict[str, Any], form: bool = False) -> dict[str, Any]:
        """Call the Web API. ``form`` is for methods that ignore a JSON body, such as users.info."""
        request = urllib.request.Request(
            f"{API}/{method}",
            data=(urllib.parse.urlencode(body) if form else json.dumps(body)).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {self.config.bot_token}",
                "Content-Type": "application/x-www-form-urlencoded" if form else "application/json; charset=utf-8",
            },
        )
        data = self._open_json(request)
        if not data.get("ok"):
            code = str(data.get("error", "unknown_error"))
            # Slack says a message may still have gone out after these two.
            raise SlackError(f"Slack {method} failed: {code}", code=code, unsure=code in ("internal_error", "fatal_error"))
        return data

    def _webhook(self, payload: dict[str, Any]) -> None:
        if not self.config.webhook_url.startswith("https://hooks.slack.com/"):
            raise SlackError("SLACK_WEBHOOK_URL must start with https://hooks.slack.com/.")
        request = urllib.request.Request(
            self.config.webhook_url,
            data=json.dumps(payload).encode(),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with self.opener(request) as response:
                body = response.read().decode()
        except (OSError, http.client.HTTPException) as error:
            raise SlackError(f"Webhook request failed: {error}", unsure=may_have_arrived(error)) from error
        if body.strip() != "ok":
            raise SlackError(f"Webhook returned: {body[:120]}")

    def _open_json(self, request: urllib.request.Request) -> dict[str, Any]:
        try:
            with self.opener(request) as response:
                return json.loads(response.read().decode())
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise SlackError(f"Could not reach Slack: {error}", unsure=may_have_arrived(error)) from error


def may_have_arrived(error: Exception) -> bool:
    """False only when Slack certainly did not take the message: it refused, or we never connected."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code >= 500
    reason = getattr(error, "reason", error)
    return not isinstance(reason, (gaierror, ConnectionRefusedError))


class SlackError(RuntimeError):
    def __init__(self, message: str, code: str | None = None, unsure: bool = False) -> None:
        super().__init__(message)
        self.code = code
        #: The message may have been posted even though we got no clear answer.
        self.unsure = unsure
