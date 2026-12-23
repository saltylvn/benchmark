"""The import page: upload a spreadsheet, see what was read, go back if it was wrong."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from flask import Flask, Response, flash, redirect, request, session, url_for

from . import auth
from .company import DEFAULT_ZONE, ZONES, check_portfolio, remove_import, save_import, today_in, undo_import
from .importer import MAX_BYTES, SHEETS, ImportProblems, read_workbook, shift, summary, text, write_workbook
from .store import JsonStore, PostgresStore
from .workspace_routes import Pages, Services

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_DEMO_JOBS = 60
MAX_COMPANY = 80


def register(
    app: Flask,
    s: Services,
    pages: Pages,
    *,
    sample: Callable[[], dict[str, Any]],
    store_for: Callable[[dict[str, str] | None], JsonStore],
    now: Callable[[], datetime],
) -> None:
    def refusal(user: dict[str, str]) -> str | None:
        """Why this person can't import here, or None."""
        if user["provider"] == "demo":
            return None
        if not (auth._split(s.env.get("ALLOWED_EMAILS", "")) or auth._split(s.env.get("ALLOWED_EMAIL_DOMAINS", ""))):
            return "Anyone with a Google or Slack account can sign in to this site right now, so real client details can't be imported yet. Set ALLOWED_EMAILS or ALLOWED_EMAIL_DOMAINS first."
        if not s.may_approve(user):
            return "Your role can't import jobs. Ask an approver on your team."
        return None

    def page(user: dict[str, str], problems: list[str] | None = None, company: str = "", zone: str = "") -> str:
        c = pages.scene()
        imported = c["imported"]
        return pages.render(
            "work_import.html",
            c,
            "jobs",
            refused=refusal(user),
            problems=problems or [],
            company=company or (c["t"]["company"] if imported else ""),
            zone=zone or (imported or {}).get("timezone") or DEFAULT_ZONE,
            zones=ZONES,
            sheets=SHEETS,
            # Render's free plan wipes its disk, and an import that vanishes overnight is worse than none.
            forgets=bool(s.env.get("RENDER")) and not isinstance(store_for(user), PostgresStore) and not s.env.get("DASHBOARD_STATE_DIR") and not c["me"]["demo"],
        )

    def back() -> Response:
        return redirect(url_for("work_import"))

    def allowed(fn: Callable[[dict[str, str]], Any]) -> Any:
        """Run a change for someone who is signed in, sent it from this site, and may import."""
        user = s.current_user()
        if not user:
            return redirect(url_for("index"))
        expected = session.get("csrf")
        if not expected or not secrets.compare_digest(request.form.get("csrf", "").encode(), expected.encode()):
            flash("This page was out of date, so nothing changed. Try again.", "error")
            return back()
        why = refusal(user)
        if why:
            flash(why, "error")
            return back()
        return fn(user)

    @app.get("/work/import")
    def work_import():
        user = s.current_user()
        return page(user) if user else redirect(url_for("index"))

    @app.post("/work/import")
    def work_import_file():
        request.max_content_length = MAX_BYTES + 64 * 1024  # this one form carries a file

        def read(user: dict[str, str]) -> Any:
            upload = request.files.get("file")
            zone = request.form.get("zone", "")
            zone = zone if zone in ZONES else DEFAULT_ZONE
            company = ""
            try:
                try:
                    company = text(request.form.get("company", ""))[:MAX_COMPANY]
                except ValueError as error:
                    raise ImportProblems([f"The company name {error}."]) from error
                if not upload or not upload.filename:
                    raise ImportProblems(["Choose a file first."])
                if not company:
                    raise ImportProblems(["Fill in your company's name."])
                today = today_in(zone, now)
                portfolio, notes = read_workbook(upload.stream.read(MAX_BYTES + 1), company, today)
                if user["provider"] == "demo" and len(portfolio["jobs"]) > MAX_DEMO_JOBS:
                    raise ImportProblems([f"The demo takes up to {MAX_DEMO_JOBS} jobs. Sign in to import them all."])
                check_portfolio(portfolio, None, today)  # if the morning check can't run on it, don't save it
            except ImportProblems as error:
                return page(user, error.problems, company, zone), 422
            store = store_for(user)
            # Held so an approval can't land while the list is being replaced.
            with s.posting:
                save_import(
                    store, portfolio, file=text(upload.filename[-80:]), by=user["name"], zone=zone, notes=notes, summary=summary(portfolio), today=today,
                )
            if user["provider"] == "demo":
                session.pop("demoApprovals", None)
            flash(f"Imported {summary(portfolio)}. The list below is today's check on them.", "sent")
            return redirect(url_for("work", view="all"))

        return allowed(read)

    @app.post("/work/import/undo")
    def work_import_undo():
        def undo(user: dict[str, str]) -> Any:
            with s.posting:
                done = undo_import(store_for(user), user["name"])
            flash("The import before this one is back." if done else "There is no earlier import to go back to.", "sent" if done else "error")
            return back()

        return allowed(undo)

    @app.post("/work/import/remove")
    def work_import_remove():
        def remove(user: dict[str, str]) -> Any:
            if request.form.get("sure") != "yes":
                flash("Tick the box first. Removing the jobs can't be undone.", "error")
                return back()
            with s.posting:
                remove_import(store_for(user), user["name"])
            if user["provider"] == "demo":
                session.pop("demoApprovals", None)
            flash("Your jobs were removed. The sample builder is showing again.", "sent")
            return back()

        return allowed(remove)

    @app.get("/work/import/<which>.xlsx")
    def work_import_download(which: str):
        user = s.current_user()
        if not user:
            return redirect(url_for("index"))
        if which == "template":
            name, body = "benchmark-template", write_workbook()
        elif which == "example":
            data = sample()["portfolio"]["data"]
            by = (date.fromisoformat(today_in(DEFAULT_ZONE, now)) - date.fromisoformat(data["today"])).days
            name, body = "benchmark-example", write_workbook(shift(data, by))
        elif which == "current":
            if refusal(user):
                flash(refusal(user), "error")
                return back()
            snap = s.snapshot(user)
            if not snap.get("imported"):
                return back()
            name, body = f"benchmark-jobs-{snap['portfolio']['sweep']['today']}", write_workbook(snap["portfolio"]["data"])
        else:
            return back()
        return Response(body, mimetype=XLSX, headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"', "Cache-Control": "no-store"})

    @app.errorhandler(413)
    def too_large(error: Exception):
        if request.path == url_for("work_import_file") and s.current_user():
            flash(f"The file is larger than {MAX_BYTES // 1024 // 1024} MB, so nothing was imported. Remove pictures and old sheets, then try again.", "error")
            return back()
        return "This request is too large.", 413
