"""Benchmark PM dashboard: what the agent team did, and why, on one page.

Run from the repo root:

    python -m dashboard            # http://127.0.0.1:5050
"""

from __future__ import annotations

import os
import secrets
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any

from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, session, url_for

from . import auth
from .automation import Webhooks, token_ok, token_status
from .insights import DEFAULT_ASSUMPTIONS, DEFAULT_SNAPSHOT, SnapshotError, build_view, load_json, load_snapshot
from .store import JsonStore, StoreError, open_store
from .company import team_snapshot, work_day
from .brief import build_brief, send_brief, with_brief
from .portfolio import build_team_view, client_view, landing
from .slack import SlackConfig, SlackConnector
from .workspace import LIVE_DAY, POSTED, TO_SEND, Sandboxes, WorkError, Workspace, current_approvals, drafted_text, mention_billed, overlay, role_of, stamp, unseen_edit_by
from . import import_routes, slack_actions, workspace_routes

RUNS = {"thursday": "08:47 request", "morning": "Morning plan"}


def provider_cards(env: dict[str, str] | None = None) -> list[dict[str, Any]]:
    env = dict(os.environ if env is None else env)
    return [
        {"id": p.id, "label": p.label, "why": p.why, "env": p.env, "ready": p.configured(env)}
        for p in auth.providers(env)
    ]


def public_url(env: dict[str, str]) -> str:
    """The site's public address: PUBLIC_URL if set, else the one Render provides."""
    return (env.get("PUBLIC_URL") or env.get("RENDER_EXTERNAL_URL") or "").rstrip("/")


def same(given: str, expected: str) -> bool:
    return secrets.compare_digest(given.encode(), expected.encode())


def create_app(
    snapshot_path: Path | str = DEFAULT_SNAPSHOT,
    assumptions_path: Path | str = DEFAULT_ASSUMPTIONS,
    slack: SlackConnector | None = None,
    env: dict[str, str] | None = None,
    auth_opener: auth.Opener | None = None,
    state_dir: Path | str | None = None,
    webhook_opener: Any = None,
    webhook_background: bool = True,
    now: Callable[[], datetime] = datetime.now,
) -> Flask:
    env = dict(os.environ if env is None else env)
    app = Flask(__name__)
    app.json.ensure_ascii = False  # show "09:00–09:40", not "–", in payload previews
    app.secret_key = env.get("DASHBOARD_SECRET") or secrets.token_hex(32)
    https = public_url(env).startswith("https://")
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=https,
        # "__Host-" makes the browser refuse the cookie unless it is Secure, host-only and Path=/.
        SESSION_COOKIE_NAME="__Host-benchmark" if https else "benchmark",
        PERMANENT_SESSION_LIFETIME=timedelta(days=14),
        # JSON bodies here are a few hundred bytes; refuse anything large before it is parsed.
        MAX_CONTENT_LENGTH=64 * 1024,
    )
    connector = slack or SlackConnector(SlackConfig.from_env(env))
    app.extensions["slack"] = connector
    # Approvals, teamwork and the Slack log survive restarts with DATABASE_URL or a state dir
    # (python -m dashboard sets one).
    store = open_store(env, state_dir)
    app.extensions["store"] = store
    connector.audit = store.get("slackLog", []) or connector.audit
    connector.on_record = lambda record: store.append("slackLog", record)
    hooks = Webhooks.from_env(
        env,
        opener=webhook_opener,
        background=webhook_background,
        on_log=lambda record: store.append("webhookLog", record, keep=100),
    )
    app.extensions["webhooks"] = hooks
    sandboxes = Sandboxes()
    # "Already posted?" and the post itself happen as one step, so two requests at once cannot both send.
    # A thread lock is enough because the service runs one worker (see wsgi.py).
    posting = threading.Lock()

    def sample() -> dict[str, Any]:
        """The made-up builder, for the public pages."""
        return load_snapshot(Path(snapshot_path))

    def store_for(user: dict[str, str] | None) -> JsonStore:
        """The team's shared store, or a demo visitor's private one."""
        if user and user["provider"] == "demo":
            if "sandbox" not in session:
                session["sandbox"] = Sandboxes.new_id()
            return sandboxes.get(session["sandbox"])
        return store

    def snapshot(user: dict[str, str] | None) -> dict[str, Any]:
        """What this person's team sees: their imported jobs as of today, or the sample. None is the team, for automations."""
        snap = team_snapshot(sample(), store_for(user), now)
        if snap.get("imported"):
            mention_billed(snap["portfolio"]["sweep"], records_for(LIVE_DAY, user))
        return snap

    def records_for(day: str, user: dict[str, str] | None) -> dict[str, Any]:
        # Demo visitors each start fresh: their approvals live in their own session, never the shared store.
        if user and user["provider"] == "demo":
            return dict(session.get("demoApprovals", {}))
        return store.get("approvals", {}).get(day, {})

    def approvals_for(day: str, user: dict[str, str] | None) -> dict[str, Any]:
        records = records_for(day, user)
        if day != LIVE_DAY:
            return records
        work = store_for(user).get("work", {}).get(day, {})
        return current_approvals(records, work, snapshot(user)["portfolio"]["sweep"]["today"])

    def workspace_for(user: dict[str, str] | None) -> Workspace:
        """The team's shared workspace, or a demo visitor's private one."""
        return workspace_on(snapshot(user), user)

    def workspace_on(snap: dict[str, Any], user: dict[str, str] | None) -> Workspace:
        key = "" if not user else "demo" if user["provider"] == "demo" else user["email"].lower()
        return Workspace(store_for(user), work_day(snap), key, snap["portfolio"]["sweep"]["today"])

    def team_brief() -> str:
        """The team's brief without what is already approved or moved to later."""
        snap = snapshot(None)
        done = approvals_for(work_day(snap), None) if snap.get("imported") else {}
        return build_brief(snap, load_json(Path(assumptions_path)), done=done)

    app.extensions["team_brief"] = team_brief

    def may_approve(user: dict[str, str]) -> bool:
        return user["provider"] == "demo" or role_of(user["email"], env, store.get("members", {})) != "member"

    def csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        return session["csrf"]

    def asset(filename: str) -> str:
        """Static URL stamped with the file's mtime, so a phone never keeps a stale stylesheet."""
        try:
            stamp = int(Path(app.static_folder, filename).stat().st_mtime)
        except OSError:
            stamp = 0
        return url_for("static", filename=filename, v=stamp)

    app.jinja_env.globals["asset"] = asset

    @app.context_processor
    def site():
        # Link previews (LinkedIn, Slack, iMessage) need absolute URLs.
        return {"site_url": public_url(env) or request.url_root.rstrip("/")}

    def csp_nonce() -> str:
        """One random nonce per response; only <script> tags that carry it may run."""
        if "csp_nonce" not in g:
            g.csp_nonce = secrets.token_urlsafe(18)
        return g.csp_nonce

    app.jinja_env.globals["csp_nonce"] = csp_nonce

    @app.after_request
    def security_headers(response):
        h = response.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "same-origin")
        h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        h.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
        if https:
            h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        # Inline scripts run only with this response's nonce; no 'unsafe-inline' for scripts.
        h.setdefault(
            "Content-Security-Policy",
            f"default-src 'self'; script-src 'self' 'nonce-{csp_nonce()}'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        if request.path.startswith("/api/"):
            h.setdefault("Cache-Control", "no-store")
        return response

    @app.errorhandler(SnapshotError)
    def snapshot_error(error):
        return f"<h1>Benchmark needs fresh data</h1><p>{error}</p>", 503

    @app.errorhandler(StoreError)
    def store_error(error):
        app.logger.error("Saved state is unreachable: %s", error)
        message = "Benchmark can't reach its saved data right now. Try again in a minute, and check an item's status before approving it again."
        if request.path.startswith("/api/"):
            return jsonify({"error": message}), 503
        return f"<h1>Try again in a minute</h1><p>{message}</p>", 503

    opener = auth_opener or auth._default_opener

    def view(run_key: str) -> dict[str, Any]:
        if run_key not in RUNS:
            abort(404)
        # Re-read on every request so a fresh `npm run export:dashboard` or an
        # edited assumptions.json shows up on reload.
        return build_view(sample(), load_json(Path(assumptions_path)), run_key)

    def current_user() -> dict[str, str] | None:
        user = session.get("user")
        if user and user["provider"] != "demo":
            # Taking someone off the sign-in list ends their access now, not when their cookie expires.
            try:
                auth.check_allowed(user["email"], env)
            except auth.AuthError:
                session.clear()
                return None
        return user

    SLACK_UNSURE = "Slack gave no clear answer, so this may already be posted. Check the channel, then open the team workspace to say what you found."
    CHANGED = "This item changed since you opened the page, so nothing was approved. Reload and read it again."
    SLACK_FAILED = "Slack did not accept the message. A teammate can see why in the Slack log."

    def is_staff(user: dict[str, str] | None) -> bool:
        """A real, signed-in teammate. Demo visitors can click around but never see team data."""
        return bool(user) and user.get("provider") != "demo"

    def visible_audit(user: dict[str, str] | None) -> list[dict[str, Any]]:
        # Real sends name the approver and their email, so only teammates see them.
        # A demo visitor sees their own previews: they may hold jobs that visitor imported.
        return list(connector.audit) if is_staff(user) else store_for(user).get("slackLog", [])

    def visible_status(user: dict[str, str] | None) -> dict[str, Any]:
        status = connector.status()
        if is_staff(user):
            return status
        return {k: status[k] for k in ("mode", "connected", "sendEnabled") if k in status}

    def signed_in(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not current_user():
                if request.path.startswith("/api/"):
                    return jsonify({"error": "Sign in or open the demo first."}), 401
                return redirect(url_for("index"))
            return fn(*args, **kwargs)

        return wrapper

    def callback_url(provider_id: str) -> str:
        base = public_url(env)
        path = url_for("auth_callback", provider_id=provider_id)
        return f"{base}{path}" if base else url_for("auth_callback", provider_id=provider_id, _external=True)

    # -- welcome and sign-in -----------------------------------------------

    @app.get("/")
    def index():
        user = current_user()
        if not user:
            snap = sample()
            return render_template("index.html", page="welcome", providers=provider_cards(env), static_mode=False, landing=landing(snap, load_json(Path(assumptions_path))))
        snap = snapshot(user)
        assumptions = load_json(Path(assumptions_path))
        status = visible_status(user)
        t = with_brief(build_team_view(snap, assumptions), snap, assumptions)
        # A teammate may have reworded a draft in the workspace; show the words an approval would cover.
        for item, now_reads in zip(t["queue"], overlay(t["queue"], workspace_for(user).items(), {}, {}), strict=True):
            item["stamp"] = stamp(item, workspace_for(user).day)
            item.update({k: now_reads[k] for k in ("subject", "body", "draftVersion")})
        return render_template(
            "index.html",
            page="app",
            static_mode=False,
            v=build_view(snap, assumptions, "thursday"),
            t=t,
            brief_at=env.get("BRIEF_AT", "").strip(),
            user=user,
            slack=status,
            can_approve=may_approve(user),
            audit=list(reversed(visible_audit(user)))[:8],
            approvals=approvals_for(work_day(snap), user),
            form_token=csrf_token(),
        )

    @app.get("/jobs/<job_id>/client")
    @signed_in
    def client_page(job_id: str):
        data = client_view(snapshot(current_user()), job_id)
        if data is None:
            abort(404)
        return render_template("client.html", c=data)

    @app.get("/demo")
    def demo():
        session.clear()
        session["user"] = dict(auth.DEMO_USER)
        return redirect(url_for("index"))

    @app.get("/login/<provider_id>")
    def login(provider_id: str):
        provider = auth.provider_by_id(provider_id, env)
        if provider is None:
            abort(404)
        if not provider.configured(env):
            flash(f"{provider.label} sign-in is not set up yet. Add {provider.env}_CLIENT_ID and {provider.env}_CLIENT_SECRET to .env, or view the demo.", "info")
            return redirect(url_for("index"))
        state = auth.new_state()
        session["oauth"] = {"state": state, "provider": provider.id}
        return redirect(auth.authorize_redirect(provider, callback_url(provider.id), state, env))

    @app.get("/auth/<provider_id>/callback")
    def auth_callback(provider_id: str):
        pending = session.pop("oauth", None)
        provider = auth.provider_by_id(provider_id, env)
        if provider is None:
            abort(404)
        if request.args.get("error"):
            flash(f"{provider.label} sign-in was cancelled.", "info")
            return redirect(url_for("index"))
        if not pending or pending["provider"] != provider_id or not same(pending["state"], request.args.get("state", "")):
            flash("That sign-in link expired. Try again.", "error")
            return redirect(url_for("index"))
        try:
            user = auth.exchange_and_identify(provider, request.args.get("code", ""), callback_url(provider.id), env, opener)
        except auth.AuthError as error:
            flash(str(error), "error")
            return redirect(url_for("index"))
        session.clear()
        session.permanent = True
        session["user"] = user
        workspace_for(user).seen(user["email"], user["name"])
        return redirect(url_for("work"))

    @app.post("/logout")
    def logout():
        # POST with the page token, so another site cannot sign a person out with a link or image.
        expected = session.get("csrf")
        if expected and same(request.form.get("csrf", ""), expected):
            session.clear()
        return redirect(url_for("index"))

    def approvable(item_id: str, work: dict[str, Any], snap: dict[str, Any], user: dict[str, str]) -> dict[str, Any] | None:
        """Find what an approval refers to: a Coordinator draft (as last edited), the digest, the day rewrite, or a heads-up."""
        sweep = snap["portfolio"]["sweep"]
        if item_id == "digest":
            done = approvals_for(work_day(snap), user) if snap.get("imported") else {}
            return {"label": "Morning brief", "owner": None, "slack": build_brief(snap, load_json(Path(assumptions_path)), done=done)}
        if item_id == "day-maria" and not snap.get("imported"):
            return {"label": "Maria's rewritten day", "owner": "maria", "slack": None}
        draft = next((d for d in sweep["drafts"] if d["id"] == item_id), None)
        if draft:
            draft = drafted_text(draft, work)
            text = f"_For {draft['to']}:_ {draft['body']}" if draft["kind"] == "slack" else None
            return {"label": draft["subject"], "owner": draft["owner"], "slack": text, "kind": draft["kind"], "amount": draft.get("amount"), "jobId": draft.get("jobId")}
        risk = next((r for r in sweep["risks"] if r["id"] == item_id), None)
        if risk:
            return {"label": risk["title"], "owner": risk["owner"], "slack": None}
        return None

    def record_approval(item_id: str, act: Any, user: dict[str, str], via: str, seen: int | None = None, shown: str | None = None) -> tuple[dict[str, Any], int]:
        """The one place an approval happens: from the page, or from an automation acting for a named person.

        An approval is final. Repeating it, or trying to move the item to later, returns the
        first record and posts nothing. A post that Slack refused is not recorded, so it can be retried.
        ``seen`` is the draft version the person read; an edited draft can't be approved unseen.
        ``shown`` is the stamp of the item on their page, refused if the item has since become something else.
        If Slack gives no clear answer the item is held until a person checks, so it is never posted twice.
        """
        if act not in ("approve", "skip"):
            return {"error": "Unknown action"}, 400
        if act == "approve" and not may_approve(user):
            return {"error": "Your role can prepare work but not approve it. Ask an approver on your team"}, 403
        brief_ts = None
        with posting:
            # Read under the lock, so an import can't swap the list between the check and the post.
            snap = snapshot(user)
            today, day = snap["portfolio"]["sweep"]["today"], work_day(snap)
            workspace = workspace_on(snap, user)
            if shown and shown != stamps(snap, day).get(item_id):
                return {"error": CHANGED}, 409
            done = approvals_for(day, user).get(item_id)
            if done and done["act"] in ("approve", act):
                return done, 200
            work = workspace.items()
            if work.get(item_id, {}).get("sending"):
                return {"error": SLACK_UNSURE}, 409
            editor = unseen_edit_by(item_id, work, seen) if act == "approve" else None
            if editor:
                return {"error": f"{editor} changed this draft. Read the new version, then approve it."}, 409
            item = approvable(item_id, work, snap, user)
            if item is None:
                return {"error": "That item is no longer in today's sweep"}, 404
            record = {"act": act, "by": user["name"], "at": datetime.now().strftime("%-I:%M %p"), "detail": "", "via": via}
            if day == LIVE_DAY:
                record["on"] = today
                if act == "approve" and item.get("kind") in TO_SEND:
                    record["toSend"] = True
                if act == "approve" and item.get("amount"):
                    record.update(lasts=True, amount=item["amount"], jobId=item["jobId"], label=item["label"])
            if act == "approve" and item["slack"]:
                if user["provider"] == "demo":
                    result = connector.preview(item["slack"], context=item["label"], approved_by=user["name"])
                    workspace.store.append("slackLog", result, keep=30)
                else:
                    if workspace.claim(item_id, user["name"]):
                        return {"error": SLACK_UNSURE}, 409
                    result = connector.send(item["slack"], context=item["label"], approved_by=f"{user['name']} ({user['email']})")
                record["detail"] = {"sent": POSTED, "dry-run": "Preview only: nothing was posted", "error": result["detail"]}[result["result"]]
                if result["result"] == "error":
                    if result.get("unsure"):
                        return {"error": SLACK_UNSURE}, 502
                    workspace.release(item_id)
                    return {"error": SLACK_FAILED}, 502
                brief_ts = result.get("ts") if item_id == "digest" else None
            elif act == "approve":
                record["detail"] = "Saved as approved. Calendar, email, and invoices stay drafts in this demo"
            if user["provider"] == "demo":
                session["demoApprovals"] = {**session.get("demoApprovals", {}), item_id: record}
                workspace.not_sent(item_id)
            else:
                workspace.decide({"id": item_id}, record)
        workspace.record({"id": item_id, "title": item["label"], "owner": item["owner"]}, user["name"], "approved" if act == "approve" else "later", record["detail"] if item["slack"] else "")
        if user["provider"] != "demo":
            # Demo clicks stay private to the visitor; real approvals are announced to automations.
            hooks.emit("approval.recorded", {"day": today, "item": {"id": item_id, "label": item["label"]}, **record, "provider": user["provider"]})
        if brief_ts and app.extensions["after_brief"]:
            app.extensions["after_brief"](brief_ts)
        return record, 200

    def settle(item: dict[str, Any], user: dict[str, str], posted: bool) -> None:
        """Someone looked in Slack after an unclear answer, and says whether the message is there."""
        workspace = workspace_for(user)
        with posting:
            claim = workspace.items().get(item["id"], {}).get("sending")
            if not claim:
                raise WorkError("A teammate already settled this. This is where it stands now.")
            if datetime.now(timezone.utc) - datetime.fromisoformat(claim["at"]) < timedelta(seconds=30):
                raise WorkError("This may still be posting. Check Slack again in half a minute.")
            if not posted:
                workspace.release(item["id"])
                return
            detail = f"{POSTED}, confirmed by {user['name']}"
            record = {"act": "approve", "by": claim["by"], "at": datetime.now().strftime("%-I:%M %p"), "detail": detail, "via": "app"}
            if workspace.day == LIVE_DAY:
                # The day it was approved, so settling yesterday's brief doesn't count as today's.
                record["on"] = claim["on"]
            workspace.decide(item, record)
        workspace.record(item, user["name"], "approved", detail)
        hooks.emit("approval.recorded", {"day": workspace.today, "item": {"id": item["id"], "label": item["title"]}, **record, "provider": user["provider"]})

    def undo_approval(item: dict[str, Any], user: dict[str, str]) -> None:
        """Take back an approval that has not gone anywhere. A message already in Slack stays approved."""
        workspace = workspace_for(user)
        with posting:
            record = approvals_for(workspace.day, user).get(item["id"])
            if not record or record["act"] != "approve" or workspace.items().get(item["id"], {}).get("sent"):
                raise WorkError("This changed since you opened the page. This is where it stands now.")
            if record.get("detail", "").startswith(POSTED):
                raise WorkError("This is already in Slack, so it can't be undone here.")
            if user["provider"] == "demo":
                session["demoApprovals"] = {k: v for k, v in session.get("demoApprovals", {}).items() if k != item["id"]}
            else:
                store.transact(lambda data: data["approvals"][workspace.day].pop(item["id"], None))
        workspace.record(item, user["name"], "undone")
        if user["provider"] != "demo":
            hooks.emit("approval.undone", {"day": workspace.today, "item": {"id": item["id"], "label": item["title"]}, "by": user["name"]})

    def stamps(snap: dict[str, Any], day: str) -> dict[str, str]:
        return {i["id"]: stamp(i, day) for i in build_team_view(snap, load_json(Path(assumptions_path)))["queue"]}

    def version(value: Any) -> int | None:
        return value if type(value) is int else None  # True is an int in Python

    def json_body() -> dict[str, Any]:
        body = request.get_json(silent=True)
        return body if isinstance(body, dict) else {}

    @app.post("/api/approve")
    @signed_in
    def api_approve():
        expected = session.get("csrf")
        if not expected or not same(request.headers.get("X-Form-Token", ""), expected):
            return jsonify({"error": "This page is out of date"}), 400
        body = json_body()
        record, status = record_approval(str(body.get("id", "")), body.get("act"), current_user(), "app", version(body.get("draftVersion")), str(body.get("stamp") or "") or None)
        return jsonify(record), status

    # -- Automation API (/api/v1): bearer token, for n8n, GitHub Actions, scripts ---

    def machine(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            state = token_status(env)
            if state != "ok":
                why = "AUTOMATION_TOKEN is not set." if state == "off" else "AUTOMATION_TOKEN must be at least 32 characters."
                return jsonify({"error": f"The automation API is off. {why}"}), 503
            if not token_ok(env, request.headers.get("Authorization")):
                return jsonify({"error": "Missing or wrong bearer token."}), 401
            return fn(*args, **kwargs)

        return wrapper

    def queue_item(i: dict[str, Any], work: dict[str, Any]) -> dict[str, Any]:
        keys = ("id", "kind", "kindLabel", "level", "owner", "ownerName", "jobId", "title", "why", "due", "dueLabel", "channel", "to", "subject", "amount", "minutes")
        # Send draftVersion and stamp back with an approval: they prove which words were read.
        words = drafted_text(i, work)
        edit = work.get(i["id"], {}).get("edit", {})
        return {**{k: i.get(k) for k in keys}, "subject": words["subject"], "body": words["body"], "draftVersion": edit.get("version", 0), "stamp": stamp(i, workspace_for(None).day)}

    @app.get("/api/v1/morning")
    @machine
    def v1_morning():
        snap = snapshot(None)
        assumptions = load_json(Path(assumptions_path))
        t = build_team_view(snap, assumptions)
        day = snap["portfolio"]["sweep"]["today"]
        done = approvals_for(work_day(snap), None)
        work = workspace_for(None).items()
        waiting = [queue_item(i, work) for i in t["queue"] if i["id"] not in done]
        return jsonify({
            "date": day,
            "company": t["company"],
            "jobs": t["counts"],
            "blocked": sum(1 for i in waiting if i["level"] == "blocked"),
            "waiting": len(waiting),
            "estimatedMinutesDrafted": round(sum(i["minutes"] or 0 for i in waiting)),
            "sinceYesterday": t["since"]["counts"],
            "items": waiting,
            "brief": team_brief(),
        })

    @app.get("/api/v1/queue")
    @machine
    def v1_queue():
        snap = snapshot(None)
        t = build_team_view(snap, load_json(Path(assumptions_path)))
        owner, level = request.args.get("owner"), request.args.get("level")
        work = workspace_for(None).items()
        items = [queue_item(i, work) for i in t["queue"] if owner in (None, i["owner"]) and level in (None, i["level"])]
        return jsonify({"date": snap["portfolio"]["sweep"]["today"], "items": items})

    @app.post("/api/v1/brief/send")
    @machine
    def v1_brief_send():
        body = json_body()
        snap = snapshot(None)
        day = snap["portfolio"]["sweep"]["today"]
        # Once per calendar day. The sample's own date never moves, so it can't be used for this.
        sent_on = day if snap.get("imported") else now().date().isoformat()
        with posting:
            if store.get("briefSent") == sent_on and not body.get("force"):
                return jsonify({"result": "already-sent", "date": day})
            result = send_brief(connector, team_brief(), after=app.extensions["after_brief"])
            if result["result"] == "error":
                if result.get("unsure"):
                    # It may be in the channel already, so a scheduled retry must not post it again. "force" still can.
                    store.set("briefSent", sent_on)
                    return jsonify({"result": "error", "detail": "Slack gave no clear answer, so the brief may already be posted. Check the channel, and use force to send it again."}), 502
                return jsonify({"result": "error", "detail": SLACK_FAILED}), 502
            if result["result"] == "sent":
                store.set("briefSent", sent_on)
        if result["result"] == "sent":
            hooks.emit("brief.sent", {"day": day, "channel": connector.config.channel})
        return jsonify({"result": result["result"], "detail": result["detail"], "date": day})

    @app.post("/api/v1/approvals")
    @machine
    def v1_approve():
        body = json_body()
        by = body["by"] if isinstance(body.get("by"), dict) else {}
        name, email = str(by.get("name", "")).strip(), str(by.get("email", "")).strip()
        if not name or "@" not in email:
            return jsonify({"error": "Say who approved it: by.name and by.email are required."}), 400
        try:
            auth.check_allowed(email, env)
        except auth.AuthError:
            return jsonify({"error": "That person is not on this team's sign-in list."}), 403
        record, status = record_approval(str(body.get("id", "")), body.get("act"), {"name": name[:80], "email": email[:120], "provider": "automation"}, "api", version(body.get("draftVersion")), str(body.get("stamp") or "") or None)
        return jsonify(record), status

    services = workspace_routes.Services(
        env=env,
        snapshot=snapshot,
        assumptions=lambda: load_json(Path(assumptions_path)),
        current_user=current_user,
        workspace_for=workspace_for,
        approvals_for=approvals_for,
        record_approval=record_approval,
        may_approve=may_approve,
        settle=settle,
        undo_approval=undo_approval,
        slack_status=visible_status,
        csrf_token=csrf_token,
        posting=posting,
    )
    pages = workspace_routes.register(app, services)
    import_routes.register(app, services, pages, sample=sample, store_for=store_for, now=now)
    app.extensions["after_brief"] = slack_actions.register(app, services, connector, public_url(env), background=webhook_background)

    # -- JSON API: the same data the page renders --------------------------

    @app.get("/api/runs/<run_key>")
    @signed_in
    def api_run(run_key: str):
        data = view(run_key)
        return jsonify({k: data[k] for k in ("insights", "ledger", "changes", "agents", "handoffs", "compliance", "guardrails")})

    @app.get("/api/team")
    @signed_in
    def api_team():
        t = build_team_view(snapshot(current_user()), load_json(Path(assumptions_path)))
        return jsonify({k: t[k] for k in ("queue", "board", "timeline", "counts", "team", "subs", "steps", "ledger", "digest")})

    @app.get("/api/snapshot")
    @signed_in
    def api_snapshot():
        return jsonify(snapshot(current_user()))

    @app.get("/api/slack/status")
    @signed_in
    def api_slack_status():
        return jsonify(visible_status(current_user()))

    @app.get("/api/slack/audit")
    @signed_in
    def api_slack_audit():
        return jsonify(visible_audit(current_user()))

    @app.get("/healthz")
    def healthz():
        # Render restarts the service if this fails, so it checks the data the pages need.
        sample()
        return {"ok": True}

    return app
