"""Teamwork on the morning queue: who has an item, what was changed, what was said.

The Coordinator still decides what is on the list. This module only records what
people do with it. No Flask and no network here: functions take data and return
data, and ``Workspace`` writes through a store.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .auth import _split
from .store import JsonStore

ROLES = {
    "admin": "Admin",
    "approver": "Approver",
    "member": "Member",
}
ROLE_NOTE = {
    "admin": "Approves, and sets what everyone else can do",
    "approver": "Approves drafts, plus everything a member does",
    "member": "Assigns, edits drafts and adds notes, but cannot approve",
}
KEEP_DAYS = 14
LIVE_DAY = "live"  # where teamwork on imported jobs is kept, because it carries on from day to day
APPROVAL_DAYS = 7
KEEP_ITEM_LOG = 60
KEEP_ACTIVITY = 300
MAX_NOTE = 1000
MAX_BODY = 4000
MAX_SUBJECT = 200


class WorkError(ValueError):
    """Something a person can fix. The message is shown to them as is."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def role_of(email: str, env: dict[str, str], members: dict[str, Any]) -> str:
    """Admins come from ADMIN_EMAILS only, so nobody can promote themselves inside the app.

    Without ADMIN_EMAILS every signed-in teammate approves, as before roles existed.
    With it, a new person starts as a member until an admin says otherwise.
    """
    admins = _split(env.get("ADMIN_EMAILS", ""))
    address = email.lower()
    if address in admins:
        return "admin"
    role = members.get(address, {}).get("role")
    if admins:
        return role if role in ("approver", "member") else "member"
    return "approver"


def current_approvals(records: dict[str, Any], today: str) -> dict[str, Any]:
    """The decisions that still stand on ``today``, for imported jobs whose list runs from day to day.

    "Later" and the morning brief last one day. An approval lasts a week: if the spreadsheet
    still shows the problem after that, someone should look again. An approved amount stays
    approved, so the same money is never asked for twice.
    """
    week_ago = (date.fromisoformat(today) - timedelta(days=APPROVAL_DAYS)).isoformat()

    def stands(item_id: str, r: dict[str, Any]) -> bool:
        if r["act"] == "skip" or item_id == "digest":
            return r.get("on") == today
        return bool(r.get("lasts")) or r.get("on", "") > week_ago

    return {k: r for k, r in records.items() if stands(k, r)}


def mention_billed(sweep: dict[str, Any], records: dict[str, Any]) -> None:
    """Say on an open invoice what was already approved on that job and has since left the list.

    Renaming a milestone or changing the contract makes a new invoice. Only a person knows
    whether it replaces the approved one, so they have to see both.
    """
    listed = {d["id"] for d in sweep["drafts"]}
    risks = {r["id"]: r for r in sweep["risks"]}
    for d in sweep["drafts"]:
        if not d.get("amount") or d["id"] in records:
            continue
        gone = [r for k, r in records.items() if r.get("lasts") and k not in listed and r["jobId"] == d.get("jobId")]
        if gone:
            said = "; ".join(f"{r['label']}, ${r['amount']:,.0f} on {r['on']}" for r in gone[-3:])
            risks[d["riskId"]]["detail"] += f" Already approved on this job: {said}. Check this isn't the same work."


def editable(item: dict[str, Any]) -> bool:
    """Amounts come from code, so anything with money in it is approved as computed or not at all."""
    return item["kind"] in ("slack", "email") and not item.get("amount")


def overlay(
    queue: list[dict[str, Any]],
    work: dict[str, Any],
    approvals: dict[str, Any],
    names: dict[str, str],
) -> list[dict[str, Any]]:
    """The Coordinator's queue with the team's state on top."""
    out = []
    for i in queue:
        w = work.get(i["id"], {})
        edit = w.get("edit") or {}
        record = approvals.get(i["id"])
        holder = w.get("assignee") or i["owner"]
        out.append(
            {
                **i,
                "subject": edit.get("subject", i.get("subject")),
                "body": edit.get("body", i.get("body")),
                "edited": edit if edit.get("body") is not None else None,
                "draftVersion": edit.get("version", 0),
                "editable": editable(i),
                "holder": holder,
                "holderName": names.get(holder, holder),
                "reassigned": holder != i["owner"],
                "state": "open" if not record else "later" if record["act"] == "skip" else "done",
                "record": record,
                "log": w.get("log", []),
                "notes": sum(1 for e in w.get("log", []) if e["act"] == "note"),
            }
        )
    return out


def unseen_edit_by(item_id: str, work: dict[str, Any], seen: int | None) -> str | None:
    """Who changed this draft since the approver read version ``seen``. None means they read the latest words."""
    edit = work.get(item_id, {}).get("edit") or {}
    if seen == edit.get("version", 0) or seen is None and edit.get("body") is None:
        return None
    return edit.get("by", "A teammate")


def drafted_text(item: dict[str, Any], work: dict[str, Any]) -> dict[str, Any]:
    """The words an approval covers: the Coordinator's draft, or the latest edit."""
    edit = work.get(item["id"], {}).get("edit") or {}
    return {**item, "subject": edit.get("subject", item["subject"]), "body": edit.get("body", item["body"])}


def is_mine(item: dict[str, Any], me: dict[str, Any]) -> bool:
    return item["holder"] == me["key"] or bool(me.get("covers")) and item["holder"] == me["covers"]


def pick(items: list[dict[str, Any]], me: dict[str, Any], view: str, state: str, q: str) -> list[dict[str, Any]]:
    words = q.lower().split()
    found = []
    for i in items:
        if i["state"] != state:
            continue
        if view == "mine" and not is_mine(i, me) or view not in ("mine", "all") and i["holder"] != view:
            continue
        text = " ".join(str(i.get(k) or "") for k in ("title", "why", "jobId", "jobName", "kindLabel", "to", "holderName")).lower()
        if all(w in text for w in words):
            found.append(i)
    return found


def fingerprint(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


class Workspace:
    """Writes one person's actions on one day's items."""

    def __init__(self, store: JsonStore, day: str, today: str | None = None):
        self.store = store
        self.day = day
        self.today = today or day

    def _standing(self, data: dict[str, Any]) -> dict[str, Any]:
        records = data.get("approvals", {}).get(self.day, {})
        return current_approvals(records, self.today) if self.day == LIVE_DAY else records

    def items(self) -> dict[str, Any]:
        return self.store.get("work", {}).get(self.day, {})

    def members(self) -> dict[str, Any]:
        return self.store.get("members", {})

    def activity(self) -> list[dict[str, Any]]:
        return self.store.get("activity", [])

    # -- one place that writes an event, on the item and in the team log

    def _log(self, data: dict[str, Any], item: dict[str, Any], who: str, act: str, text: str = "") -> dict[str, Any]:
        days = data.setdefault("work", {})
        entry = days.setdefault(self.day, {}).setdefault(item["id"], {})
        for old in sorted(days)[:-KEEP_DAYS]:
            del days[old]
        event = {"at": now_iso(), "by": who, "act": act, "text": text}
        log = entry.setdefault("log", [])
        log.append(event)
        del log[:-KEEP_ITEM_LOG]
        feed = data.setdefault("activity", [])
        feed.append({**event, "day": self.day, "itemId": item["id"], "title": item["title"]})
        del feed[:-KEEP_ACTIVITY]
        return entry

    def record(self, item: dict[str, Any], who: str, act: str, text: str = "") -> None:
        self.store.transact(lambda data: self._log(data, item, who, act, text))

    def note(self, item: dict[str, Any], who: str, text: str) -> None:
        text = text.strip()
        if not text:
            raise WorkError("Write the note first.")
        if len(text) > MAX_NOTE:
            raise WorkError(f"Keep a note under {MAX_NOTE:,} characters.")
        self.record(item, who, "note", text)

    def assign(self, item: dict[str, Any], who: str, to: str, names: dict[str, str]) -> None:
        if to not in names:
            raise WorkError("Pick someone on this team.")

        def change(data: dict[str, Any]) -> None:
            current = data.get("work", {}).get(self.day, {}).get(item["id"], {}).get("assignee") or item["owner"]
            if current == to:
                return
            self._log(data, item, who, "assigned", names[to])["assignee"] = to

        self.store.transact(change)

    def edit(self, item: dict[str, Any], who: str, subject: str, body: str, seen: int) -> None:
        """Save new wording. ``seen`` is the version the person had open, so nobody overwrites a teammate."""
        if not editable(item):
            raise WorkError("This draft can't be edited here because its amount is computed. Approve it, or move it to later.")
        subject, body = subject.strip(), body.replace("\r\n", "\n").strip()
        if not body:
            raise WorkError("The draft can't be empty.")
        if len(body) > MAX_BODY or len(subject) > MAX_SUBJECT:
            raise WorkError(f"Keep the draft under {MAX_BODY:,} characters and the subject under {MAX_SUBJECT}.")
        original = body == item["body"] and (not subject or subject == item["subject"])

        def change(data: dict[str, Any]) -> None:
            if self._standing(data).get(item["id"], {}).get("act") == "approve":
                raise WorkError("This draft is already approved, so it can't change.")
            before = data.get("work", {}).get(self.day, {}).get(item["id"], {}).get("edit") or {}
            version = before.get("version", 0)
            if version != seen:
                raise WorkError(f"{before.get('by', 'A teammate')} changed this draft while you were editing. Your version was not saved. Read theirs, then edit again.")
            if original and before.get("body") is None:
                return  # nothing changed
            entry = self._log(data, item, who, "restored" if original else "edited")
            # The version keeps counting after a restore, so an old open page can never match again.
            entry["edit"] = {"version": version + 1, "by": who, "at": now_iso()}
            if not original:
                entry["edit"].update(subject=subject or item["subject"], body=body)

        self.store.transact(change)

    # -- people

    def seen(self, email: str, name: str) -> None:
        """Remember a teammate at sign-in, so others can assign work to them."""

        def change(data: dict[str, Any]) -> None:
            data.setdefault("members", {}).setdefault(email.lower(), {}).update(name=name, lastSeen=now_iso())

        self.store.transact(change)

    def set_role(self, email: str, role: str) -> None:
        if role not in ("approver", "member"):
            raise WorkError("Pick Approver or Member. Admins are set with ADMIN_EMAILS.")

        def change(data: dict[str, Any]) -> None:
            members = data.setdefault("members", {})
            if email not in members:
                raise WorkError("That person has not signed in yet.")
            members[email]["role"] = role

        self.store.transact(change)

    def reopen(self, item: dict[str, Any], who: str) -> None:
        """Bring back an item someone moved to later. An approval is final and stays."""

        def change(data: dict[str, Any]) -> None:
            day = data.get("approvals", {}).get(self.day, {})
            if day.get(item["id"], {}).get("act") == "skip":
                del day[item["id"]]
                self._log(data, item, who, "reopened")

        self.store.transact(change)

    def set_covers(self, key: str, name: str, pm: str | None) -> None:
        def change(data: dict[str, Any]) -> None:
            data.setdefault("members", {}).setdefault(key, {"name": name})["covers"] = pm

        self.store.transact(change)


class Sandboxes:
    """A private, in-memory workspace for each demo visitor. Oldest ones are dropped past the limit."""

    def __init__(self, limit: int = 100):
        self.limit = limit
        self._stores: OrderedDict[str, JsonStore] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def new_id() -> str:
        return secrets.token_urlsafe(18)

    def get(self, sandbox_id: str) -> JsonStore:
        with self._lock:
            store = self._stores.pop(sandbox_id, None) or JsonStore(None)
            self._stores[sandbox_id] = store
            while len(self._stores) > self.limit:
                self._stores.popitem(last=False)
            return store
