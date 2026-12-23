"""The team's own jobs: what was imported, what day it is for them, and this morning's check.

``record`` is the small note kept in the store under ``company``: who imported which file,
when, and the names of the saved copies of the data. The check itself is the TypeScript
Coordinator, bundled into sweep.mjs, so imported jobs and the sample follow the same rules.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import threading
from collections import OrderedDict
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .insights import HERE, SnapshotError
from .store import JsonStore
from .workspace import KEEP_ACTIVITY, LIVE_DAY, now_iso, waits_to_send

SCRIPT = HERE / "sweep.mjs"
DEFAULT_ZONE = "America/Denver"
ZONES = {
    "America/New_York": "Eastern",
    "America/Chicago": "Central",
    "America/Denver": "Mountain",
    "America/Phoenix": "Arizona",
    "America/Los_Angeles": "Pacific",
    "America/Anchorage": "Alaska",
    "Pacific/Honolulu": "Hawaii",
}
KEEP_QUIET_DAYS = 60
KEEP_SWEEPS = 24

_sweeps: OrderedDict[str, dict[str, Any]] = OrderedDict()
_lock = threading.Lock()


class CheckError(SnapshotError):
    """The morning check could not run on imported jobs."""


def today_in(zone: str, now: Callable[[], datetime]) -> str:
    """Today's date where the team works. A server clock on UTC is already on tomorrow each evening."""
    try:
        return now().astimezone(ZoneInfo(zone)).date().isoformat()
    except (ZoneInfoNotFoundError, ValueError):
        return now().date().isoformat()


def _before(day: str) -> str:
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


def run_check(data: dict[str, Any], before: dict[str, Any] | None) -> dict[str, Any]:
    """Run the Coordinator on one day's jobs. The last few results are kept, since pages ask often."""
    question = json.dumps({"data": data, "before": before}, sort_keys=True)
    key = hashlib.sha256(question.encode()).hexdigest()
    with _lock:
        if key in _sweeps:
            _sweeps.move_to_end(key)
        else:
            _sweeps[key] = _run(question)
            while len(_sweeps) > KEEP_SWEEPS:
                _sweeps.popitem(last=False)
        return copy.deepcopy(_sweeps[key])  # callers may change what they get


def _run(question: str) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        raise CheckError("Imported jobs need Node.js on this server, and it was not found.")
    try:
        # Only PATH is passed on, so the script never sees the server's keys.
        done = subprocess.run([node, str(SCRIPT)], input=question.encode(), capture_output=True, timeout=30, check=True, env={"PATH": os.environ.get("PATH", "")})
        return json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        raise CheckError("The morning check could not finish on the imported jobs.") from error


def check_portfolio(data: dict[str, Any], before: dict[str, Any] | None, today: str) -> dict[str, Any]:
    """The snapshot's ``portfolio`` for one day: the jobs, the sweep, and what changed since yesterday."""
    dated = {**data, "today": today}
    result = run_check(dated, {**before, "today": _before(today)} if before else None)
    return {"data": dated, **result}


def team_snapshot(sample: dict[str, Any], store: JsonStore, now: Callable[[], datetime]) -> dict[str, Any]:
    """The snapshot for this team: their imported jobs as of today, or the sample until they import."""
    record = store.get("company")
    if not record:
        return sample
    today = today_in(record["timezone"], now)
    data = store.blob(record["data"])
    if record["importedOn"] < today:
        before = data  # nothing was imported today, so only the date moved
    else:
        before = store.blob(record["before"]) if record.get("before") else None
    return {
        **sample,
        "portfolio": check_portfolio(data, before, today),
        "imported": {k: record.get(k) for k in ("file", "by", "at", "timezone", "notes", "summary")} | {"canUndo": bool(record.get("undo"))},
    }


def work_day(snapshot: dict[str, Any]) -> str:
    """Where today's teamwork is stored. Imported jobs carry on from day to day; the sample is one fixed day."""
    return LIVE_DAY if snapshot.get("imported") else snapshot["portfolio"]["sweep"]["today"]


def _blobs(record: dict[str, Any] | None) -> set[str]:
    if not record:
        return set()
    return {n for n in (record["data"], record.get("before")) if n} | _blobs(record.get("undo"))


def _log(data: dict[str, Any], who: str, act: str, title: str) -> None:
    feed = data.setdefault("activity", [])
    feed.append({"at": now_iso(), "by": who, "act": act, "text": "", "day": LIVE_DAY, "itemId": "", "title": title})
    del feed[:-KEEP_ACTIVITY]


def _forget_old(data: dict[str, Any], today: str) -> None:
    """Drop teamwork nobody has touched for two months. Approved amounts and unsent emails stay."""
    cutoff = (date.fromisoformat(today) - timedelta(days=KEEP_QUIET_DAYS)).isoformat()
    work = data.get("work", {}).get(LIVE_DAY, {})
    approvals = data.get("approvals", {}).get(LIVE_DAY, {})
    for item_id in [k for k, a in approvals.items() if not a.get("lasts") and not waits_to_send(a, work.get(k, {})) and a.get("on", "") < cutoff]:
        del approvals[item_id]
    # What a kept approval says about being sent stays with it, and so does an unanswered "is this in Slack?".
    for item_id in [k for k, w in work.items() if k not in approvals and not w.get("sending") and (w.get("log") or [{"at": ""}])[-1]["at"][:10] < cutoff]:
        del work[item_id]


def save_import(store: JsonStore, portfolio: dict[str, Any], *, file: str, by: str, zone: str, notes: list[str], summary: str, today: str) -> None:
    """Replace the team's jobs. The previous import is kept so it can be brought back."""
    name = store.put_blob(portfolio)

    def change(data: dict[str, Any]) -> dict[str, Any]:
        old = data.get("company")
        before = None
        if old:
            before = old["data"] if old["importedOn"] < today else old.get("before")
        data["company"] = {
            "data": name, "before": before, "importedOn": today, "at": now_iso(), "by": by, "file": file, "timezone": zone, "notes": notes, "summary": summary,
            "undo": {k: v for k, v in old.items() if k != "undo"} if old else None,
        }
        _forget_old(data, today)
        _log(data, by, "imported", f"{file}: {summary}")
        return data["company"]

    store.keep_blobs(_blobs(store.transact(change)))


def undo_import(store: JsonStore, by: str) -> bool:
    """Go back to the import before this one."""

    def change(data: dict[str, Any]) -> dict[str, Any] | None:
        undo = (data.get("company") or {}).get("undo")
        if undo:
            data["company"] = {**undo, "undo": None}
            _log(data, by, "undid", f"Back to {undo['file']}")
        return data.get("company") if undo else None

    record = store.transact(change)
    if record:
        store.keep_blobs(_blobs(record))
    return bool(record)


def remove_import(store: JsonStore, by: str) -> None:
    """Delete the imported jobs and show the sample again."""

    def change(data: dict[str, Any]) -> None:
        if data.pop("company", None):
            _log(data, by, "removed", "The sample builder is showing again")

    store.transact(change)
    store.keep_blobs(set())
