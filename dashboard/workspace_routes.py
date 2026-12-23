"""The team workspace: pages under /work and the forms on them.

Every action is a plain form post that redirects, so it works on a slow phone
and without JavaScript. static/workspace.js only adds live refresh.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
from typing import Any
from urllib.parse import quote
import secrets
import threading

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, session, url_for
from markupsafe import Markup

from .auth import AuthError, _split, check_allowed
from .portfolio import build_team_view, job_cards, lookahead, short
from .workspace import (
    MAX_NOTE, MAX_SUBJECT, POSTED, ROLE_NOTE, ROLES, TO_SEND, EditClash, WorkError, Workspace,
    alerts_for, body_limit, fingerprint, is_mine, overlay, pick, role_of, stamp,
)

STATES = {"open": "Open", "ready": "To send", "later": "Later", "done": "Done"}
ACTS = {
    "assigned": "gave this to",
    "edited": "edited the draft",
    "restored": "put back the original draft",
    "note": "wrote",
    "approved": "approved this",
    "later": "moved this to later",
    "reopened": "reopened this",
    "imported": "imported jobs",
    "undid": "undid an import",
    "removed": "removed the imported jobs",
    "sent": "sent this",
    "unsent": "said this has not been sent after all",
    "undone": "took back the approval",
}


@dataclass(frozen=True)
class Services:
    """What the pages borrow from create_app, so approvals and sign-in stay in one place."""

    env: dict[str, str]
    snapshot: Callable[[dict[str, str] | None], dict[str, Any]]
    assumptions: Callable[[], dict[str, Any]]
    current_user: Callable[[], dict[str, str] | None]
    workspace_for: Callable[[dict[str, str] | None], Workspace]
    approvals_for: Callable[[str, dict[str, str] | None], dict[str, Any]]
    record_approval: Callable[..., tuple[dict[str, Any], int]]
    may_approve: Callable[[dict[str, str]], bool]
    settle: Callable[[dict[str, Any], dict[str, str], bool], None]
    undo_approval: Callable[[dict[str, Any], dict[str, str]], None]
    slack_status: Callable[[dict[str, str] | None], dict[str, Any]]
    csrf_token: Callable[[], str]
    posting: threading.Lock


def when(iso: str) -> Markup:
    """A time the browser rewrites in the reader's own time zone; UTC without JavaScript."""
    at = datetime.fromisoformat(iso)
    return Markup('<time datetime="{}">{}</time>').format(iso, at.strftime("%b %-d, %-I:%M %p UTC"))


def mail_link(item: dict[str, Any]) -> str | None:
    to = item.get("to") or ""
    if item["kind"] not in ("email", "invoice") or "@" not in to[1:] or " " in to:
        return None
    return f"mailto:{quote(to, safe='@')}?subject={quote(item['subject'])}&body={quote(item['body'])}"


def outcome(item: dict[str, Any], slack: dict[str, Any], demo: bool) -> str:
    """What pressing the approve button will really do."""
    if item["kind"] == "slack":
        if not demo and slack.get("connected") and slack.get("sendEnabled"):
            return f"Approving posts this to your team's Slack channel right away, marked for {item['to']}." if item.get("to") else "Approving posts this to your team's Slack channel right away."
        return "Slack sending is off, so approving records your decision and posts nothing."
    if item["kind"] in ("email", "invoice"):
        return "Approving marks this ready. You then send it from your own mail app."
    if item["kind"] == "heads-up":
        return "There is nothing to send. Mark it handled once it's sorted."
    return "Approving records the decision. It changes nobody's calendar or workload."


@dataclass(frozen=True)
class Pages:
    """For other modules that add a page to the workspace."""

    scene: Callable[[], dict[str, Any]]
    render: Callable[..., str]


def saved_words(item: dict[str, Any], record: dict[str, Any]) -> str:
    """What to tell the person who just approved, including when nothing left the building."""
    if item["kind"] == "heads-up":
        return f"Handled: {item['title']}"
    if item["kind"] == "slack":
        return f"Approved: {item['title']}. {'Posted to Slack' if record['detail'].startswith(POSTED) else 'Nothing was posted, because Slack sending is off'}."
    if item["kind"] in TO_SEND:
        return f"Approved: {item['title']}. It still has to be sent."
    return f"Approved: {item['title']}"


def register(app: Flask, s: Services) -> Pages:
    app.jinja_env.filters["when"] = when
    app.jinja_env.filters["short_date"] = short

    def allowed(email: str) -> bool:
        try:
            check_allowed(email, s.env)
        except AuthError:
            return False
        return True

    def scene() -> dict[str, Any]:
        """Everything a workspace page needs, read once."""
        user = s.current_user()
        demo = user["provider"] == "demo"
        workspace = s.workspace_for(user)
        saved = workspace.store.read()  # once, so the whole page shows one moment
        members = saved.get("members", {})
        key = "demo" if demo else user["email"].lower()
        if key not in members and not demo:
            workspace.seen(user["email"], user["name"])
            saved = workspace.store.read()
            members = saved["members"]
        me = {
            "key": key,
            "name": user["name"],
            "demo": demo,
            # The demo opens on Maria's desk so "My work" has something in it.
            "covers": members.get(key, {}).get("covers", "maria" if demo else None),
            "role": "approver" if demo else role_of(user["email"], s.env, members),
        }
        me["canApprove"] = s.may_approve(user)
        snap = s.snapshot(user)
        t = build_team_view(snap, s.assumptions())
        pms = {o["id"]: o["name"] for o in t["owners"]}
        if me["covers"] not in pms:
            me["covers"] = None
        everyone = {k: p["name"] for k, p in t["people"].items()} | {k: m["name"] for k, m in members.items()} | {key: user["name"]}
        current = {k: m for k, m in members.items() if k == key or (k != "demo" and allowed(k))}
        # Someone who runs a PM's jobs is already on the list under that PM's name.
        assignable = dict(pms) | {k: n for k, n in everyone.items() if (k in current or k == key) and not members.get(k, {}).get("covers") and not (k == key and me["covers"])}
        runs = {pm: [k for k, m in current.items() if m.get("covers") == pm] for pm in pms}
        roles_matter = bool(_split(s.env.get("ADMIN_EMAILS", "")))
        hints = {}
        for k in assignable if not demo else ():
            who = runs[k] if k in pms else [k]
            if not who:
                hints[k] = "hasn't signed in"
            elif roles_matter and any(role_of(w, s.env, members) != "member" for w in who):
                hints[k] = "can approve"
        cards = {c["jobId"]: c for c in job_cards(snap["portfolio"])}
        work, approvals = saved.get("work", {}).get(workspace.day, {}), s.approvals_for(workspace.day, user)
        for i in t["queue"]:
            i["jobName"] = cards[i["jobId"]]["name"] if i.get("jobId") in cards else None
        items = overlay(t["queue"], work, approvals, everyone)
        alerts = alerts_for(me, saved.get("activity", []), members.get(key, {}))
        fresh = {}
        for a in alerts:
            if a["unread"] and a["day"] == workspace.day:
                fresh.setdefault(a["itemId"], []).append(a)
        # A teammate named like one of the project managers is almost always that person.
        same_name = next((pm for pm, name in pms.items() if name.lower() == user["name"].lower() and not runs[pm]), None)
        people = {k: [m.get("name"), m.get("role"), m.get("covers")] for k, m in members.items()}
        return {
            "user": user,
            "me": me,
            "t": t,
            "snap": snap,
            "workspace": workspace,
            "day": workspace.day,
            "imported": snap.get("imported"),
            "members": current,
            "alerts": alerts,
            "unread": sum(1 for a in alerts if a["unread"]),
            "fresh": fresh,
            "activity": saved.get("activity", []),
            "hints": hints,
            "isPm": same_name if not me["covers"] and "covers" not in members.get(key, {}) else None,
            "names": everyone,
            "assignable": assignable,
            "pms": pms,
            "cards": cards,
            "items": items,
            "myOpen": sum(1 for i in items if i["state"] in ("open", "ready") and is_mine(i, me)),
            "version": fingerprint(workspace.day, t["today"], (snap.get("imported") or {}).get("at"), work, approvals, people),
        }

    def page(template: str, c: dict[str, Any], here: str, **more: Any) -> str:
        return render_template(template, here=here, form_token=s.csrf_token(), acts=ACTS, **{k: v for k, v in c.items() if k not in ("snap", "workspace", "activity")}, **more)

    def signed_in(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not s.current_user():
                if request.method == "POST":
                    flash("You were signed out, so nothing was saved. Sign in and try again.", "error")
                return redirect(url_for("index"))
            if request.method == "POST":
                expected = session.get("csrf")
                if not expected or not secrets.compare_digest(request.form.get("csrf", "").encode(), expected.encode()):
                    flash("This page was out of date, so nothing changed. Try again.", "error")
                    return redirect(url_for("work"))
            return fn(*args, **kwargs)

        return wrapper

    def filters(c: dict[str, Any]) -> dict[str, str]:
        """The list the person is looking at, kept in the URL so it can be shared and survives a form post."""
        view, state = request.args.get("view", "mine"), request.args.get("state", "open")
        return {
            "view": view if view in ("mine", "all") or view in c["assignable"] else "mine",
            "state": state if state in STATES else "open",
            "q": request.args.get("q", "").strip()[:80],
        }

    def find(c: dict[str, Any], item_id: str) -> dict[str, Any]:
        item = next((i for i in c["items"] if i["id"] == item_id), None)
        if item is None:
            abort(404)
        return item

    def queue_page(item_id: str | None = None, typed: dict[str, str] | None = None, leftover: str = "") -> str:
        c = scene()
        f = filters(c)
        shown = pick(c["items"], c["me"], f["view"], f["state"], f["q"])
        item = find(c, item_id) if item_id else shown[0] if shown else None
        alerts_here = c["fresh"].get(item_id, [])
        # A page that refreshed itself in the background has not been read by anyone.
        if alerts_here and "X-Live-Refresh" not in request.headers:
            c["workspace"].mark_read(c["me"]["name"], item_id, c["me"]["covers"])
            c["unread"] -= len(alerts_here)
            del c["fresh"][item_id]
        # A search that finds nothing here says where the match is instead of looking empty.
        elsewhere = [(k, n) for k in STATES if (n := len(pick(c["items"], c["me"], "all", k, f["q"])))] if f["q"] and not shown else []
        return page(
            "work_queue.html",
            c,
            "queue",
            f=f,
            states=STATES,
            counts={k: len(pick(c["items"], c["me"], f["view"], k, f["q"])) for k in STATES},
            shown=shown,
            item=item,
            picked=bool(item_id),
            alerts_here=alerts_here,
            leftover=leftover,
            brief_unsure=c["workspace"].items().get("digest", {}).get("sending"),
            elsewhere=elsewhere,
            typed=typed,
            stamp=stamp(next(i for i in c["t"]["queue"] if i["id"] == item["id"]), c["workspace"].day) if item else "",
            sends=bool(item) and item["kind"] == "slack" and not c["me"]["demo"] and bool(s.slack_status(c["user"]).get("sendEnabled")),
            outcome=outcome(item, s.slack_status(c["user"]), c["me"]["demo"]) if item else "",
            mail=mail_link(item) if item else None,
            limits={"note": MAX_NOTE, "body": body_limit(item) if item else 0, "subject": MAX_SUBJECT},
        )

    @app.get("/work")
    @signed_in
    def work():
        return queue_page()

    @app.get("/work/items/<item_id>")
    @signed_in
    def work_item(item_id: str):
        return queue_page(item_id)

    def settle_brief(c: dict[str, Any], posted: bool):
        """The brief is approved on the Overview page, so it has no item page of its own."""
        try:
            if not c["me"]["canApprove"]:
                raise WorkError("Only someone who can approve can settle this.")
            s.settle({"id": "digest", "title": "Morning brief", "owner": None}, c["user"], posted)
            flash("Recorded as posted." if posted else "You can approve the morning brief again.", "sent")
        except WorkError as error:
            flash(str(error), "error")
        return redirect(url_for("work"))

    @app.post("/work/items/<item_id>/<act>")
    @signed_in
    def work_act(item_id: str, act: str):
        c = scene()
        if item_id == "digest" and act in ("posted", "retry"):
            return settle_brief(c, act == "posted")
        f, item, form = filters(c), find(c, item_id), request.form
        workspace, who = c["workspace"], c["me"]["name"]
        # Write against the Coordinator's own draft, not the edited copy on screen.
        source = next(i for i in c["t"]["queue"] if i["id"] == item_id)
        seen = form.get("seen", "")
        seen_version = int(seen) if seen.isascii() and seen.isdigit() and len(seen) < 7 else -1
        done = None
        try:
            if form.get("stamp") and form["stamp"] != stamp(source, workspace.day):
                raise WorkError("The list was updated since you opened that page, so nothing changed. This is what the item says now.")
            if act in ("approve", "later"):
                shown = [i["id"] for i in pick(c["items"], c["me"], f["view"], f["state"], f["q"])]
                record, status = s.record_approval(item_id, "approve" if act == "approve" else "skip", c["user"], "app", seen_version)
                if status != 200:
                    raise WorkError(record["error"].rstrip(".") + ".")
                if act == "later" and record["act"] == "approve":
                    raise WorkError(f"{record['by']} already approved this.")
                if record["by"] != who:
                    done = f"{record['by']} had already done this."
                elif act == "approve":
                    done = saved_words(item, record)
                else:
                    done = f"Moved to later: {item['title']}"
                # An approved email still has to be sent by hand, so stay on it. Otherwise go to the next item.
                if not (act == "approve" and item["kind"] in TO_SEND) and item_id in shown:
                    at = shown.index(item_id)
                    rest = shown[at + 1 :] + shown[:at]
                    back = url_for("work_item", item_id=item_id, view=f["view"], state="later" if act == "later" else "done")
                    link = "See it" if act == "approve" and record["detail"].startswith(POSTED) else "See it or undo"
                    flash(Markup('{} <a href="{}">{}</a>').format(done, back, link), "sent")
                    return redirect(url_for("work_item", item_id=rest[0], **f) if rest else url_for("work", **f))
            elif act == "reopen":
                if c["me"]["demo"]:
                    mine = dict(session.get("demoApprovals", {}))
                    if mine.get(item_id, {}).get("act") == "skip":
                        del mine[item_id]
                        session["demoApprovals"] = mine
                        workspace.record(source, who, "reopened")
                else:
                    workspace.reopen(source, who)
                done = "Back in the open list."
            elif act == "assign":
                to = form.get("to", "")
                workspace.assign(source, who, to, c["assignable"], form.get("note", ""))
                done = f"{c['assignable'][to]} has this now" + (", and will see it after signing in." if c["hints"].get(to) == "hasn't signed in" else " and will see it under Activity." if to != c["me"]["key"] else ".")
            elif act == "sent":
                if item["state"] != "ready":
                    raise WorkError("Only an approved email or invoice can be marked sent.")
                workspace.mark_sent(source, who)
                done = f"Marked sent: {item['title']}"
            elif act == "unsent":
                workspace.unmark_sent(source, who)
                done = "Back in To send."
            elif act == "undo":
                if not c["me"]["canApprove"]:
                    raise WorkError("Only someone who can approve can take an approval back.")
                else:
                    s.undo_approval(source, c["user"])
                    done = "The approval was taken back. This is open again."
            elif act in ("posted", "retry"):
                if not c["me"]["canApprove"]:
                    raise WorkError("Only someone who can approve can settle this.")
                s.settle(source, c["user"], act == "posted")
                done = "Recorded as posted." if act == "posted" else "You can approve this again."
            elif act in ("edit", "restore"):
                # Held so the words can't change between someone's approval and the post it triggers.
                with s.posting:
                    if s.approvals_for(workspace.day, c["user"]).get(item_id, {}).get("act") == "approve":
                        raise WorkError("This draft is already approved, so it can't change.")
                    text = source if act == "restore" else form
                    workspace.edit(source, who, text.get("subject") or "", text.get("body") or "", seen_version)
                done = "Original draft restored." if act == "restore" else "Draft saved."
            elif act == "note":
                workspace.note(source, who, form.get("text", ""))
            else:
                abort(404)
        except EditClash as error:
            if act == "restore":
                flash(f"{error.by} changed this draft since you opened it, so nothing was put back.", "error")
                return redirect(url_for("work_item", item_id=item_id, **f))
            flash(str(error), "error")
            return queue_page(item_id, {"subject": form.get("subject", ""), "body": form.get("body", "")}), 409
        except WorkError as error:
            flash(str(error), "error")
            words = form.get({"edit": "body", "note": "text", "assign": "note"}.get(act, ""), "").strip()
            if words:
                return queue_page(item_id, leftover=words), 409
        else:
            if done:
                flash(done, "sent")
        # Follow the item to the list it is in now, so the tabs match what is on screen.
        state = next(i["state"] for i in scene()["items"] if i["id"] == item_id)
        return redirect(url_for("work_item", item_id=item_id, **{**f, "state": state}))

    @app.get("/work/jobs")
    @signed_in
    def work_jobs():
        c = scene()
        pm = request.args.get("pm", "")
        rank = {"behind": 0, "at-risk": 1, "on-track": 2}
        rows = sorted((j for j in c["cards"].values() if pm not in c["pms"] or j["pm"] == pm), key=lambda j: (rank[j["status"]], j["jobId"]))
        waiting = {j["jobId"]: sum(1 for i in c["items"] if i["jobId"] == j["jobId"] and i["state"] in ("open", "ready")) for j in rows}
        return page("work_jobs.html", c, "jobs", rows=rows, waiting=waiting, pm=pm if pm in c["pms"] else "")

    @app.get("/work/jobs/<job_id>")
    @signed_in
    def work_job(job_id: str):
        c = scene()
        job = c["cards"].get(job_id)
        if job is None:
            abort(404)
        days = [{**d, "events": [e for e in d["events"] if e["jobId"] == job_id]} for d in lookahead(c["snap"]["portfolio"])]
        related = [i for i in c["items"] if i["jobId"] == job_id]
        ids = {i["id"]: i["title"] for i in related}
        story = [e for e in reversed(c["activity"]) if e["itemId"] in ids and e["day"] == c["workspace"].day][:30]
        return page(
            "work_job.html",
            c,
            "jobs",
            job=job,
            days=[d for d in days if d["events"]],
            todo=[i for i in related if i["state"] != "done"],
            finished=[i for i in related if i["state"] == "done"],
            story=story,
            titles=ids,
            states=STATES,
        )

    @app.get("/work/people")
    @signed_in
    def work_people():
        c = scene()
        env = s.env
        listed = [
            {"key": k, "name": m["name"], "role": role_of(k, env, c["members"]), "covers": c["pms"].get(m.get("covers") or ""), "lastSeen": m.get("lastSeen")}
            for k, m in c["members"].items()
            if k != "demo"
        ]
        load = {w["personId"]: {"open": 0, **w} for w in c["t"]["team"]}
        for i in c["items"]:
            if i["state"] in ("open", "ready") and i["holder"] in load:
                load[i["holder"]]["open"] += 1
        return page(
            "work_people.html",
            c,
            "people",
            listed=sorted(listed, key=lambda m: m["name"].lower()),
            load=list(load.values()),
            roles=ROLES,
            role_note=ROLE_NOTE,
            admins_set=bool(_split(env.get("ADMIN_EMAILS", ""))),
            open_door=not (_split(env.get("ALLOWED_EMAILS", "")) or _split(env.get("ALLOWED_EMAIL_DOMAINS", ""))),
        )

    @app.post("/work/people/role")
    @signed_in
    def work_role():
        c = scene()
        if c["me"]["role"] != "admin":
            flash("Only an admin can change roles.", "error")
            return redirect(url_for("work_people"))
        email, role = request.form.get("email", ""), request.form.get("role", "")
        try:
            if role_of(email, s.env, c["members"]) == "admin":
                raise WorkError("Admins are set with ADMIN_EMAILS, not here.")
            c["workspace"].set_role(email, role)
            flash(f"{c['names'][email]} is now {ROLES[role].lower()}.", "sent")
        except WorkError as error:
            flash(str(error), "error")
        return redirect(url_for("work_people"))

    @app.post("/work/people/covers")
    @signed_in
    def work_covers():
        c = scene()
        pm = request.form.get("pm") or None
        if pm is not None and pm not in c["pms"]:
            flash("Pick a project manager from the list.", "error")
        else:
            c["workspace"].set_covers(c["me"]["key"], c["me"]["name"], pm)
            flash(f"My work now includes {c['pms'][pm]}'s items." if pm else "My work now shows only items given to you.", "sent")
        return redirect(url_for("work" if request.form.get("back") == "work" else "work_people"))

    @app.get("/work/activity")
    @signed_in
    def work_activity():
        c = scene()
        titles = {i["id"]: i["title"] for i in c["items"]}
        return page("work_activity.html", c, "activity", titles=titles, events=list(reversed(c["activity"]))[:100])

    @app.post("/work/activity/read")
    @signed_in
    def work_read():
        c = scene()
        c["workspace"].mark_read(c["me"]["name"])
        return redirect(url_for("work_activity"))

    @app.get("/api/work/version")
    def work_version():
        """Changes whenever a teammate does something, so open pages know to refresh."""
        if not s.current_user():
            return jsonify({"error": "Sign in or open the demo first."}), 401
        return jsonify({"version": scene()["version"]})

    return Pages(scene=scene, render=page)
