"""The 8:00 morning brief: what needs you, what's slipping, and where every job stands.

    python -m dashboard.brief                 # print the team brief
    python -m dashboard.brief --for maria     # one PM's brief
    python -m dashboard.brief --send          # post it to SLACK_CHANNEL (needs SLACK_SEND_ENABLED=1)

Set ``BRIEF_AT=08:00`` and the dashboard server posts the team brief once a day
at that local time. It is the one automatic post Benchmark makes, and it only
goes to the internal team channel. Client emails, sub nudges, and invoices
still wait for a person to approve them.
"""

from __future__ import annotations

import argparse
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from collections.abc import Callable, Collection

from .insights import DEFAULT_ASSUMPTIONS, DEFAULT_SNAPSHOT, SnapshotError, load_json, load_snapshot
from .portfolio import build_team_view, first
from .slack import SlackConfig, SlackConnector
from .store import DEFAULT_STATE_DIR, StoreError, open_store

MAX_ITEMS = 6
#: Posts the buttons in the brief's thread, given the brief's ts. None when buttons are off.
After = Callable[[str], None]
log = logging.getLogger(__name__)


def build_brief(snapshot: dict[str, Any], assumptions: dict[str, Any], person: str | None = None, done: Collection[str] = ()) -> str:
    """``done`` holds the ids of items someone already decided on, which the brief leaves out."""
    t = build_team_view(snapshot, assumptions)
    queue = [i for i in t["queue"] if person in (None, i["owner"]) and i["id"] not in done]
    blocked = [i for i in queue if i["level"] == "blocked"]
    name = t["people"][person]["name"] if person else None
    jobs = [c for col in t["board"] for c in col["jobs"] if person in (None, c["pm"])]

    lines = [
        f"*Good morning{', ' + first(name) if name else ''}. {t['todayLabel']}.*",
        f"{len(blocked)} blocked, {len(queue) - len(blocked)} more waiting. "
        f"About {round(sum(i['minutes'] for i in queue))} minutes of follow-ups are already drafted."
        if queue
        else "Nothing is waiting on you this morning.",
        "",
    ]
    since = t["since"]
    moved = [i for g in since["groups"] if g["tone"] != "news" for i in g["items"] if person in (None, i.get("owner"))]
    if moved:
        lines.append(f"*Since yesterday* ({since['counts']['worse']} slipped, {since['counts']['better']} moved forward)" if not person else "*Since yesterday*")
        for i in moved[:MAX_ITEMS]:
            lines.append(f"{i['mark']} {i['title']}")
        if len(moved) > MAX_ITEMS:
            lines.append(f"• …and {len(moved) - MAX_ITEMS} more in Today")
        lines.append("")
    if queue:
        lines.append("*Needs you first*")
        for i in queue[:MAX_ITEMS]:
            owner = "" if person else f" ({first(i['ownerName'])})"
            said = any(w in i["title"].lower() for w in ("today", "tomorrow"))
            due = f" · {i['dueLabel']}" if i.get("dueLabel") and not said else ""
            lines.append(f"• {i['title']}{owner}{due}")
        if len(queue) > MAX_ITEMS:
            lines.append(f"• …and {len(queue) - MAX_ITEMS} more in Today")
        lines.append("")

    order = {"behind": 0, "at-risk": 1, "on-track": 2}
    lines.append("*Jobs*")
    for c in sorted(jobs, key=lambda c: (order[c["status"]], c["jobId"])):
        mark = {"behind": "🔴", "at-risk": "🟠", "on-track": "🟢"}[c["status"]]
        who = "" if person else f" · {first(c['pmName'])}"
        lines.append(f"{mark} {c['jobId']} {c['name']}{who} · {c['percent']}% · {c['reason']}")

    if not person:
        heavy = [w for w in t["team"] if w["load"] == "heavy"]
        if heavy:
            lines += ["", "*Team*"] + [f"• {w['name']} is at {w['hours']} of {w['capacity']} h. A handoff is drafted in Team." for w in heavy]
    lines += ["", "_Open Benchmark to approve. Nothing has been sent to clients or subs._"]
    return "\n".join(lines)


def with_brief(t: dict[str, Any], snapshot: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    """Put the real morning brief in the Messages tab's first card."""
    text = build_brief(snapshot, assumptions)
    for group in t["messages"]:
        for item in group["entries"]:
            if item["kind"] == "digest":
                item["body"] = text
    t["brief"] = text
    return t


def send_brief(connector: SlackConnector, text: str, label: str = "Morning brief", after: After | None = None) -> dict[str, Any]:
    if after:
        text += "\n_Or approve the most urgent ones in this message's thread._"
    result = connector.send(text, context=label, approved_by="Benchmark schedule")
    if after and result["result"] == "sent":
        after(result["ts"])
    return result


def start_scheduler(
    connector: SlackConnector,
    at: str,
    snapshot_path: Path = DEFAULT_SNAPSHOT,
    assumptions_path: Path = DEFAULT_ASSUMPTIONS,
    now: Callable[[], datetime] = datetime.now,
    sleep: Callable[[float], None] = time.sleep,
    text: Callable[[], str] | None = None,
    after: After | None = None,
) -> threading.Thread:
    """Post the team brief once a day at ``at`` (HH:MM, local time). ``text`` writes it; the default reads the sample."""
    hour, minute = (int(x) for x in at.split(":"))
    state = {"last": None}

    def tick() -> bool:
        current = now()
        if (current.hour, current.minute) >= (hour, minute) and state["last"] != current.date():
            state["last"] = current.date()
            brief = text() if text else build_brief(load_snapshot(snapshot_path), load_json(assumptions_path))
            send_brief(connector, brief, label=f"Morning brief {current:%a %b %d}", after=after)
            return True
        return False

    def loop() -> None:
        # Skip a brief that was due before the server started, so a restart at 9:30 doesn't post a stale one.
        start = now()
        if (start.hour, start.minute) > (hour, minute):
            state["last"] = start.date()
        while True:
            try:
                tick()
            except (SnapshotError, StoreError) as error:
                # Nothing was posted. Try again shortly instead of losing the brief for good.
                log.warning("The morning brief could not be written: %s", error)
                state["last"] = None
            sleep(30)

    thread = threading.Thread(target=loop, name="morning-brief", daemon=True)
    thread.tick = tick  # type: ignore[attr-defined]  # exposed for tests
    thread.start()
    return thread


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print or send the Benchmark morning brief.")
    parser.add_argument("--for", dest="person", help="PM id: maria in the sample, p-first-last for imported jobs")
    parser.add_argument("--send", action="store_true", help="post to Slack (needs SLACK_SEND_ENABLED=1)")
    args = parser.parse_args(argv)
    from .__main__ import load_dotenv

    load_dotenv(Path.cwd() / ".env")
    from .company import team_snapshot, work_day
    from .workspace import current_approvals

    store = open_store(dict(os.environ), os.environ.get("DASHBOARD_STATE_DIR") or DEFAULT_STATE_DIR)
    snap = team_snapshot(load_snapshot(DEFAULT_SNAPSHOT), store, datetime.now)
    done = current_approvals(store.get("approvals", {}).get(work_day(snap), {}), store.get("work", {}).get(work_day(snap), {}), snap["portfolio"]["sweep"]["today"]) if snap.get("imported") else {}
    text = build_brief(snap, load_json(DEFAULT_ASSUMPTIONS), args.person, done)
    print(text)
    if args.send:
        result = send_brief(SlackConnector(SlackConfig.from_env()), text)
        print(f"\n[{result['result']}] {result['detail']}")
        return 0 if result["result"] != "error" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
