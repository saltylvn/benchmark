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
MAX_SLACK = 2800  # Slack refuses a text block over 3,000 characters, and the "For ..." prefix needs room
POSTED = "Posted to Slack"
TO_SEND = ("email", "invoice")  # Benchmark never sends these itself, so a person says when they went out


class WorkError(ValueError):
    """Something a person can fix. The message is shown to them as is."""


class EditClash(WorkError):
    """Someone else saved first. The page keeps what this person typed."""

    def __init__(self, by: str):
        super().__init__(f"{by} changed this draft while you were editing. Yours is not saved yet. Theirs is shown first and yours is in the editor below.")
        self.by = by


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


def waits_to_send(record: dict[str, Any], work: dict[str, Any]) -> bool:
    """An approved email or invoice that nobody has marked as sent."""
    return bool(record.get("toSend")) and not work.get("sent")


def current_approvals(records: dict[str, Any], work: dict[str, Any], today: str) -> dict[str, Any]:
    """The decisions that still stand on ``today``, for imported jobs whose list runs from day to day.

    "Later" and the morning brief last one day. An approval lasts a week: if the spreadsheet
    still shows the problem after that, someone should look again. The week starts when the email
    goes out, so nothing leaves the To send list by itself. An approved amount stays approved,
    so the same money is never asked for twice.
    """
    week_ago = (date.fromisoformat(today) - timedelta(days=APPROVAL_DAYS)).isoformat()

    def stands(item_id: str, r: dict[str, Any]) -> bool:
        if r["act"] == "skip" or item_id == "digest":
            return r.get("on") == today
        w = work.get(item_id, {})
        acted = max(r.get("on", ""), (w.get("sent") or {}).get("on", ""))
        return bool(r.get("lasts")) or waits_to_send(r, w) or acted > week_ago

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


def body_limit(item: dict[str, Any]) -> int:
    return MAX_SLACK if item["kind"] == "slack" else MAX_BODY


def stamp(item: dict[str, Any], day: str) -> str:
    """Identifies exactly what a page showed, so a click on an old page can't land on a different item."""
    return fingerprint(day, [item.get(k) for k in ("id", "kind", "to", "title", "subject", "body", "amount")])


def current_edit(item: dict[str, Any], work: dict[str, Any]) -> dict[str, Any]:
    """The saved edit, or nothing when the item's amount is computed and its words are therefore locked."""
    return (work.get(item["id"], {}).get("edit") or {}) if editable(item) else {}


def state_of(item: dict[str, Any], w: dict[str, Any], record: dict[str, Any] | None) -> str:
    if not record:
        return "open"
    if record["act"] == "skip":
        return "later"
    return "ready" if item["kind"] in TO_SEND and not w.get("sent") else "done"


def can_undo(state: str, record: dict[str, Any] | None) -> bool:
    """Anything can be taken back except a message that is already in Slack."""
    return state in ("ready", "done") and bool(record) and record["act"] == "approve" and not record.get("detail", "").startswith(POSTED)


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
        edit = current_edit(i, work)
        record = approvals.get(i["id"])
        state = state_of(i, w, record)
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
                "state": state,
                "canUndo": can_undo(state, record),
                "sent": w.get("sent") if record else None,
                "unsure": w.get("sending"),
                "record": record,
                "log": w.get("log", []),
                "notes": sum(1 for e in w.get("log", []) if e["act"] == "note" or e.get("note")),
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
    edit = current_edit(item, work)
    return {**item, "subject": edit.get("subject", item.get("subject")), "body": edit.get("body", item.get("body"))}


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
        said = [f"{e['text']} {e.get('note', '')}" for e in i.get("log", [])]
        text = " ".join([str(i.get(k) or "") for k in ("title", "why", "jobId", "jobName", "kindLabel", "to", "holderName", "subject", "body")] + said).lower()
        if all(w in text for w in words):
            found.append(i)
    return found


def alerts_for(me: dict[str, Any], activity: list[dict[str, Any]], member: dict[str, Any]) -> list[dict[str, Any]]:
    """What teammates did that this person should know about, newest first, each marked read or unread."""
    mine = {me["key"], me.get("covers")} - {None}
    read_to, read = member.get("readTo", 0), set(member.get("read", []))
    return [
        {**e, "unread": e["n"] > read_to and e["n"] not in read, "toMe": e.get("to") in mine}
        for e in reversed(activity)
        if mine & set(e.get("for", [])) and e.get("byKey") != me["key"]
    ]


def fingerprint(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


class Workspace:
    """Writes one person's actions on one day's items. ``key`` is who is acting, so they aren't alerted to their own work."""

    def __init__(self, store: JsonStore, day: str, key: str = "", today: str | None = None):
        self.store = store
        self.day = day
        self.key = key
        self.today = today or day

    def _standing(self, data: dict[str, Any]) -> dict[str, Any]:
        records = data.get("approvals", {}).get(self.day, {})
        return current_approvals(records, data.get("work", {}).get(self.day, {}), self.today) if self.day == LIVE_DAY else records

    def items(self) -> dict[str, Any]:
        return self.store.get("work", {}).get(self.day, {})

    def members(self) -> dict[str, Any]:
        return self.store.get("members", {})

    def activity(self) -> list[dict[str, Any]]:
        return self.store.get("activity", [])

    # -- one place that writes an event, on the item and in the team log

    def _entry(self, data: dict[str, Any], item_id: str) -> dict[str, Any]:
        days = data.setdefault("work", {})
        entry = days.setdefault(self.day, {}).setdefault(item_id, {})
        for kept in (days, data.get("approvals", {})):
            for old in sorted(kept)[:-KEEP_DAYS]:
                del kept[old]
        return entry

    def _log(self, data: dict[str, Any], item: dict[str, Any], who: str, act: str, text: str = "", note: str = "", to: str | None = None) -> dict[str, Any]:
        entry = self._entry(data, item["id"])
        event = {"at": now_iso(), "by": who, "act": act, "text": text}
        if note:
            event["note"] = note
        # Tell whoever holds it, plus everyone who has worked on it. An edit only matters to the holder.
        involved = entry.setdefault("people", [])
        tell = {to, entry.get("assignee") or item.get("owner")} | (set() if act in ("edited", "restored") else set(involved))
        if self.key and self.key not in involved:
            involved.append(self.key)
        data["seq"] = data.get("seq", 0) + 1
        log = entry.setdefault("log", [])
        log.append(event)
        del log[:-KEEP_ITEM_LOG]
        feed = data.setdefault("activity", [])
        feed.append({**event, "n": data["seq"], "day": self.day, "itemId": item["id"], "title": item["title"], "byKey": self.key, "to": to, "for": sorted(tell - {None, "", self.key})})
        del feed[:-KEEP_ACTIVITY]
        return entry

    def record(self, item: dict[str, Any], who: str, act: str, text: str = "") -> None:
        self.store.transact(lambda data: self._log(data, item, who, act, text))

    @staticmethod
    def _clean(text: str) -> str:
        # Postgres can't store a NUL character, so it never gets that far.
        return text.replace("\r\n", "\n").replace("\x00", "").strip()

    def _note(self, text: str) -> str:
        text = self._clean(text)
        if len(text) > MAX_NOTE:
            raise WorkError(f"Keep a note under {MAX_NOTE:,} characters.")
        return text

    def note(self, item: dict[str, Any], who: str, text: str) -> None:
        text = self._note(text)
        if not text:
            raise WorkError("Write the note first.")
        self.record(item, who, "note", text)

    def assign(self, item: dict[str, Any], who: str, to: str, names: dict[str, str], note: str = "") -> None:
        if to not in names:
            raise WorkError("Pick someone on this team.")
        note = self._note(note)

        def change(data: dict[str, Any]) -> None:
            current = data.get("work", {}).get(self.day, {}).get(item["id"], {}).get("assignee") or item["owner"]
            if current == to:
                if not note:
                    raise WorkError(f"{names[to]} already has this.")
                self._log(data, item, who, "note", note)
                return
            self._log(data, item, who, "assigned", names[to], note, to)["assignee"] = to

        self.store.transact(change)

    def edit(self, item: dict[str, Any], who: str, subject: str, body: str, seen: int) -> None:
        """Save new wording. ``seen`` is the version the person had open, so nobody overwrites a teammate."""
        if not editable(item):
            raise WorkError("This draft can't be edited here because its amount is computed. Approve it, or move it to later.")
        subject, body = self._clean(subject), self._clean(body)
        if not body:
            raise WorkError("The draft can't be empty.")
        if len(body) > body_limit(item) or len(subject) > MAX_SUBJECT:
            raise WorkError(f"Keep the draft under {body_limit(item):,} characters and the subject under {MAX_SUBJECT}.")
        original = body == item["body"] and (not subject or subject == item["subject"])

        def change(data: dict[str, Any]) -> None:
            if self._standing(data).get(item["id"], {}).get("act") == "approve":
                raise WorkError("This draft is already approved, so it can't change.")
            if data.get("work", {}).get(self.day, {}).get(item["id"], {}).get("sending"):
                raise WorkError("This may already be in Slack, so its words can't change until someone checks.")
            before = data.get("work", {}).get(self.day, {}).get(item["id"], {}).get("edit") or {}
            version = before.get("version", 0)
            if version != seen:
                raise EditClash(before.get("by", "A teammate"))
            if original and before.get("body") is None:
                return  # nothing changed
            entry = self._log(data, item, who, "restored" if original else "edited")
            # The version keeps counting after a restore, so an old open page can never match again.
            entry["edit"] = {"version": version + 1, "by": who, "at": now_iso()}
            if not original:
                entry["edit"].update(subject=subject or item["subject"], body=body)

        self.store.transact(change)

    # -- sending: a claim is saved before Slack is called, so an unclear answer never leads to a second post

    def claim(self, item_id: str, who: str) -> dict[str, Any] | None:
        """Take the right to post this item. Returns the earlier claim if somebody has it already."""

        def change(data: dict[str, Any]) -> dict[str, Any] | None:
            entry = self._entry(data, item_id)
            done = self._standing(data).get(item_id, {})
            if done.get("act") == "approve":
                return {"by": done["by"], "at": now_iso()}
            if entry.get("sending"):
                return entry["sending"]
            entry["sending"] = {"by": who, "at": now_iso(), "on": self.today}
            return None

        return self.store.transact(change)

    def release(self, item_id: str) -> None:
        """Slack did not take it, so it can be tried again."""
        self.store.transact(lambda data: self._entry(data, item_id).pop("sending", None))

    def decide(self, item: dict[str, Any], record: dict[str, Any]) -> None:
        """Save an approval or a "later", and end any claim, in one write.

        A new decision starts over: if last week's approval was sent and ran out, this one still has to be.
        """

        def change(data: dict[str, Any]) -> None:
            data.setdefault("approvals", {}).setdefault(self.day, {})[item["id"]] = record
            entry = self._entry(data, item["id"])
            entry.pop("sending", None)
            entry.pop("sent", None)

        self.store.transact(change)

    def not_sent(self, item_id: str) -> None:
        self.store.transact(lambda data: self._entry(data, item_id).pop("sent", None))

    def mark_sent(self, item: dict[str, Any], who: str) -> None:
        def change(data: dict[str, Any]) -> None:
            if not self._entry(data, item["id"]).get("sent"):
                self._log(data, item, who, "sent")["sent"] = {"by": who, "at": now_iso(), "on": self.today}

        self.store.transact(change)

    def unmark_sent(self, item: dict[str, Any], who: str) -> None:
        def change(data: dict[str, Any]) -> None:
            if not self._entry(data, item["id"]).pop("sent", None):
                raise WorkError("This is already back in To send.")
            self._log(data, item, who, "unsent")

        self.store.transact(change)

    def mark_read(self, name: str, item_id: str | None = None, covers: str | None = None) -> None:
        """Alerts on one item were opened, or all of them were."""

        def change(data: dict[str, Any]) -> None:
            member = data.setdefault("members", {}).setdefault(self.key, {"name": name})
            if item_id is None:
                member["readTo"], member["read"] = data.get("seq", 0), []
                return
            fresh = [a["n"] for a in alerts_for({"key": self.key, "covers": covers}, data.get("activity", []), member) if a["unread"] and a["itemId"] == item_id and a["day"] == self.day]
            member["read"] = (member.get("read", []) + fresh)[-KEEP_ACTIVITY:]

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
