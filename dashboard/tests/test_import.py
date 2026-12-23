import io
import json
import os
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import openpyxl

from dashboard import company
from dashboard.app import create_app
from dashboard.importer import MAX_BYTES, MAX_ROWS, ImportProblems, day, percent, read_upload, read_workbook, shift, write_workbook
from dashboard.insights import DEFAULT_SNAPSHOT, load_snapshot
from dashboard.slack import SlackConfig, SlackConnector
from dashboard.store import JsonStore, PostgresStore
from dashboard.tests.test_dashboard import FakeResponse
from dashboard.workspace import current_approvals

TODAY = "2027-02-10"  # a Wednesday
JOB = {"Job number": 7, "Job name": "Smith bath", "Project manager": "Pat Lee", "Stage": "In progress"}
ENV = {"DASHBOARD_SECRET": "x" * 32, "AUTOMATION_TOKEN": "t" * 40, "ALLOWED_EMAIL_DOMAINS": "acme.example"}
MACHINE = {"Authorization": f"Bearer {'t' * 40}"}


def book(**sheets):
    """A workbook from {sheet: [row dicts]}."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        page = wb.create_sheet(name.replace("_", " "))
        heads = list(dict.fromkeys(k for r in rows for k in r))
        page.append(heads)
        for r in rows:
            page.append([r.get(h) for h in heads])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def read(**sheets):
    return read_workbook(book(**sheets), "Acme", TODAY)


def sample():
    return load_snapshot(DEFAULT_SNAPSHOT)["portfolio"]["data"]


class ReaderTest(unittest.TestCase):
    def problems(self, data):
        with self.assertRaises(ImportProblems) as caught:
            read_workbook(data, "Acme", TODAY)
        return "\n".join(caught.exception.problems)

    def test_the_sample_survives_a_round_trip(self):
        data = sample()
        got, notes = read_workbook(write_workbook(data), data["company"], data["today"])
        self.assertEqual(notes, [])
        mine = company.run_check({**got, "today": data["today"]}, None)["sweep"]
        theirs = company.run_check(data, None)["sweep"]
        strip = lambda s: sorted((r["kind"], r["level"], r["title"], r["detail"]) for r in s["risks"])  # noqa: E731
        self.assertEqual(strip(mine), strip(theirs))
        self.assertEqual(sorted(d["body"] for d in mine["drafts"]), sorted(d["body"] for d in theirs["drafts"]))
        again, _ = read_workbook(write_workbook(got), data["company"], data["today"])
        self.assertEqual(again, got)

    def test_one_small_job_list_is_enough(self):
        got, notes = read(Sheet1=[{"Job #": "24/013", "Project": "Smith bath", "PM": "Pat Lee", "Customer": "Jo Smith", "Price": "$21,500"}])
        job = got["jobs"][0]
        self.assertEqual((job["id"], job["stage"], job["contract"], job["client"]), ("24-013", "in-progress", 21500, "Jo Smith"))
        self.assertEqual(got["people"][0]["name"], "Pat Lee")
        self.assertIn("Pat Lee", " ".join(notes))
        self.assertIn("no milestones", " ".join(notes))
        self.assertNotIn("NaN", json.dumps(company.run_check({**got, "today": TODAY}, None)))

    def test_csv_with_a_title_row_and_semicolons(self):
        got, _ = read_workbook("Jobs 2027;;\n;;\nJob number;Job name;Project manager\n7;Peña roof;Zoë\n".encode("cp1252"), "Acme", TODAY)
        self.assertEqual(got["jobs"][0]["name"], "Peña roof")
        self.assertEqual(got["people"][0]["name"], "Zoë")

    def test_every_problem_names_its_sheet_and_row(self):
        text = self.problems(book(
            Jobs=[JOB, {**JOB, "Job name": "Twice"}, {"Job number": 8, "Job name": "", "Project manager": "Pat Lee", "Stage": "Vibes", "Contract": "lots", "Client email": "a@b"}],
            Milestones=[
                {"Job number": 7, "Milestone": "Demo", "Planned": "31/12/2026", "Done": None, "Bill %": 60},
                {"Job number": 9, "Milestone": "Demo", "Planned": "2/1/2027", "Done": None, "Bill %": None},
                {"Job number": 7, "Milestone": "Tile", "Planned": "2/1/2027", "Done": "3/1/2027", "Bill %": 60},
                {"Job number": 7, "Milestone": "Paint", "Planned": "2/2/2027", "Done": "yes", "Bill %": "#REF!"},
            ],
            Bookings=[{"Sub": "Ghost Electric", "Job number": 7, "Date": "2/12/2027"}],
        ))
        for expected in (
            "Jobs, row 3: job 7 is listed twice.",
            "Jobs, row 4: Job name is empty.",
            "Jobs, row 4: Stage: “Vibes” is not a stage.",
            "Jobs, row 4: Contract: “lots” is not a number.",
            "Jobs, row 4: Client email: “a@b” is not one email address.",
            "Milestones, row 2: Planned: “31/12/2026” is not a date. Write it like 3/14/2027.",
            "Milestones, row 3: job 9 is not on the Jobs sheet.",
            "Milestones, row 4: Done is in the future, 2027-03-01.",
            "Milestones, row 5: Done: “yes” is not a date.",
            "Milestones, row 5: Bill % has a formula error, #REF!.",
            "Bookings, row 2: Ghost Electric is not on the Subs sheet.",
        ):
            self.assertIn(expected, text)

    def test_billing_over_the_contract_is_refused(self):
        steps = [{"Job number": 7, "Milestone": m, "Planned": "3/1/2027", "Bill %": 60} for m in ("Demo", "Tile")]
        self.assertIn("job 7 adds up to 120%", self.problems(book(Jobs=[JOB], Milestones=steps)))

    def test_billing_needs_a_contract_and_paid_is_not_billed(self):
        step = {"Job number": 7, "Milestone": "Demo", "Planned": "2/1/2027", "Done": "2/1/2027", "Bill %": 30, "Paid": "No", "Invoiced": "Yes"}
        self.assertIn("job 7 needs a Contract", self.problems(book(Jobs=[JOB], Milestones=[step])))
        got, _ = read(Jobs=[{**JOB, "Contract": 1000}], Milestones=[step])
        self.assertTrue(got["jobs"][0]["milestones"][0]["invoiced"])

    def test_finished_jobs_leave_with_their_rows(self):
        got, notes = read(
            Jobs=[JOB, {**JOB, "Job number": 8, "Stage": "Complete"}],
            Milestones=[{"Job number": 8, "Milestone": "Demo", "Planned": "1/1/2026"}],
        )
        self.assertEqual([j["id"] for j in got["jobs"]], ["7"])
        self.assertIn("1 finished or cancelled job left out.", notes)

    def test_unused_sheets_and_columns_are_named(self):
        _, notes = read(Jobs=[{**JOB, "Favourite colour": "blue"}], Payroll=[{"Name": "x"}])
        self.assertIn("Favourite colour", " ".join(notes))
        self.assertIn("Payroll", " ".join(notes))

    def test_cells(self):
        for value in ("20%", 20, 0.2, "20"):
            self.assertEqual(percent(value), 0.2)
        self.assertEqual(percent(1), 1)
        for value in ("3/14/2027", "3/14/27", "2027-03-14", "Mar 14, 2027", "2027-03-14 00:00:00", datetime(2027, 3, 14, 9)):
            self.assertEqual(day(value), "2027-03-14")

    def test_a_name_cannot_ping_a_slack_channel_or_become_a_formula(self):
        got, _ = read(Jobs=[{**JOB, "Job name": "Smith <!channel>\nbath", "Client": "\u202e=1+1"}])
        self.assertEqual(got["jobs"][0]["name"], "Smith !channel bath")
        page = openpyxl.load_workbook(io.BytesIO(write_workbook(got)))["Jobs"]
        client = next(c for c in page[2] if c.value == "=1+1")
        self.assertEqual(client.data_type, "s")

    def test_files_that_are_not_job_lists(self):
        self.assertIn("older .xls", self.problems(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"0" * 100))
        self.assertIn("not a spreadsheet", self.problems(b"%PDF\x00\x01"))
        self.assertIn("could not be opened", self.problems(b"PK\x03\x04garbage"))
        self.assertIn("larger than", self.problems(b"a" * (MAX_BYTES + 1)))
        self.assertIn("no sheet named Jobs", self.problems(book(A=[JOB], B=[JOB])))
        self.assertIn("columns named Job name and Project manager", self.problems(book(Jobs=[{"Job number": 1}])))
        self.assertIn("no open jobs", self.problems(write_workbook()))
        self.assertIn("more than", self.problems(b"Job number,Job name,Project manager\n" + b"1,a,b\n" * (MAX_ROWS + 1)))

    def test_a_zip_bomb_is_never_unpacked(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("xl/worksheets/sheet1.xml", b"0" * (41 * 1024 * 1024))
        self.assertLess(len(out.getvalue()), MAX_BYTES)
        with mock.patch("openpyxl.load_workbook") as opened:
            self.assertIn("too large once opened", self.problems(out.getvalue()))
        opened.assert_not_called()

    def test_a_workbook_built_to_waste_time_is_refused(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("xl/styles.xml", b"<xf/>" * 1_000_000)
        with mock.patch("openpyxl.load_workbook") as opened:
            self.assertIn("too large once opened", self.problems(out.getvalue()))
        opened.assert_not_called()
        self.assertIn("more than 40 sheets", self.problems(book(**{f"S{n}": [JOB] for n in range(41)})))

    def test_a_hostile_upload_is_stopped_by_the_memory_limit(self):
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(write_workbook())) as good, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as bad:
            for part in good.infolist():
                cells = b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1">' + b"<c/>" * 7_000_000 + b"</row></sheetData></worksheet>"
                bad.writestr(part.filename, cells if part.filename == "xl/worksheets/sheet2.xml" else good.read(part.filename))
        self.assertLess(len(out.getvalue()), 60_000)
        with self.assertRaises(ImportProblems):
            read_upload(out.getvalue(), "Acme", TODAY)
        self.assertEqual(read_upload(book(Jobs=[{**JOB, "Job name": "Peña"}]), "Zoë's", TODAY)[0]["jobs"][0]["name"], "Peña")

    def test_empty_formatted_rows_do_not_count(self):
        wb = openpyxl.load_workbook(io.BytesIO(book(Jobs=[JOB])))
        wb["Jobs"].cell(MAX_ROWS + 500, 1).number_format = "0"
        out = io.BytesIO()
        wb.save(out)
        self.assertEqual(len(read_workbook(out.getvalue(), "Acme", TODAY)[0]["jobs"]), 1)


class ApprovalsCarryOverTest(unittest.TestCase):
    def test_how_long_a_decision_stands(self):
        records = {
            "later": {"act": "skip", "on": "2027-02-09"},
            "digest": {"act": "approve", "on": "2027-02-09"},
            "recent": {"act": "approve", "on": "2027-02-04"},
            "old": {"act": "approve", "on": "2027-02-03"},
            "invoice": {"act": "approve", "on": "2026-10-01", "lasts": True},
        }
        self.assertEqual(set(current_approvals(records, {}, TODAY)), {"recent", "invoice"})
        self.assertEqual(set(current_approvals(records, {}, "2027-02-09")), {"later", "digest", "recent", "old", "invoice"})

    def test_an_approved_email_waits_until_it_is_sent_then_lasts_a_week(self):
        records = {"email": {"act": "approve", "on": "2026-12-01", "toSend": True}}
        for work, stands in (
            ({}, True),
            ({"email": {"sent": {"on": "2027-02-04"}}}, True),
            ({"email": {"sent": {"on": "2027-02-03"}}}, False),
        ):
            self.assertEqual(bool(current_approvals(records, work, TODAY)), stands, work)

    def test_cleaning_up_keeps_what_is_unfinished(self):
        old, gone = [{"at": "2026-10-01T09:00:00+00:00"}], {"act": "approve", "on": "2026-10-01"}
        sent = {"log": old, "sent": {"on": "2026-10-01"}}
        data = {
            "work": {"live": {"unsent": {"log": old}, "sent": sent, "paid": sent, "unsure": {"log": old, "sending": {"by": "Pat"}}, "quiet": {"log": old}}},
            "approvals": {"live": {"unsent": {**gone, "toSend": True}, "sent": {**gone, "toSend": True}, "paid": {**gone, "toSend": True, "lasts": True}}},
        }
        company._forget_old(data, TODAY)
        self.assertEqual(set(data["approvals"]["live"]), {"unsent", "paid"})
        self.assertEqual(set(data["work"]["live"]), {"unsent", "paid", "unsure"})


class Site:
    """An app whose clock the test controls."""

    def __init__(self, env=None, state_dir=None):
        self.clock = datetime(2027, 2, 10, 16, 0, tzinfo=timezone.utc)  # 9:00 in Denver
        self.slack = SlackConnector(SlackConfig(bot_token="xoxb", channel="C1", send_enabled=True), opener=lambda request: FakeResponse(b'{"ok": true}'))
        self.app = create_app(env={**ENV, **(env or {})}, slack=self.slack, state_dir=state_dir, webhook_background=False, now=lambda: self.clock)
        self.store = self.app.extensions["store"]

    def person(self, name="Pat Lee"):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user"] = {"name": name, "email": f"{name.split()[0].lower()}@acme.example", "provider": "google", "providerLabel": "Google"}
        client.get("/work")
        return client

    def demo(self):
        client = self.app.test_client()
        client.get("/demo")
        client.get("/work")
        return client

    def queue(self):
        return self.app.test_client().get("/api/v1/morning", headers=MACHINE).get_json()


def post(client, path, follow=True, **form):
    with client.session_transaction() as sess:
        token = sess["csrf"]
    return client.post(path, data={"csrf": token, **form}, follow_redirects=follow, content_type="multipart/form-data")


def upload(client, data, name="jobs.xlsx", zone="America/Denver", **more):
    return post(client, "/work/import", file=(io.BytesIO(data), name), company="Acme Homes", zone=zone, **more)


def jobs_file(**changes):
    """One job with a finished unbilled milestone, a quiet client, and an uninsured sub."""
    job = {**JOB, "Client": "Jo Smith", "Client email": "jo@example.com", "Contract": 20000, "Last client update": "2/1/2027", **changes}
    return book(
        Jobs=[job],
        Milestones=[
            {"Job number": 7, "Milestone": "Demo", "Planned": "2/5/2027", "Done": "2/5/2027", "Bill %": 30},
            {"Job number": 7, "Milestone": "Tile", "Planned": "2/12/2027", "Done": None, "Bill %": 70},
        ],
        Subs=[{"Company": "Volt Electric", "Insurance ends": "1/31/2027"}],
        Bookings=[{"Sub": "volt electric", "Job number": 7, "Date": "2/19/2027", "Work": "Wiring"}],
    )


def html(response):
    return response.get_data(as_text=True)


class ImportPageTest(unittest.TestCase):
    def setUp(self):
        self.site = Site()
        self.pat = self.site.person()

    def item(self, kind):
        return next(i for i in self.site.queue()["items"] if i["kindLabel"] == kind)

    def test_the_team_sees_its_own_jobs_and_todays_date(self):
        self.assertIn("made-up builder", html(self.pat.get("/work/import")))
        page = html(upload(self.pat, jobs_file()))
        self.assertIn("Imported 1 job, 2 milestones, 1 sub, 1 booking", page)
        self.assertIn("Volt Electric insurance expired", page)
        self.assertIn("Wed, Feb 10", page)
        self.assertNotIn("Rivera", page)
        for path in ("/", "/work", "/work/jobs", "/work/jobs/7", "/work/people", "/work/activity", "/work/import", "/jobs/7/client", "/api/team"):
            response = self.pat.get(path)
            self.assertEqual(response.status_code, 200, path)
            for made_up in ("Rivera", "Summit Ridge", "Maria"):
                self.assertNotIn(made_up, html(response).split("<script")[0], path)
        morning = self.site.queue()
        self.assertEqual((morning["date"], morning["company"]), (TODAY, "Acme Homes"))
        self.assertIn("Wed, Feb 10", morning["brief"])

    def test_visitors_and_the_public_page_keep_the_sample(self):
        upload(self.pat, jobs_file())
        self.assertNotIn("Acme", html(self.site.app.test_client().get("/")))
        for path in ("/", "/work", "/work/jobs", "/api/snapshot", "/api/team"):
            self.assertNotIn("Acme", html(self.site.demo().get(path)), path)
        self.assertEqual(self.site.demo().get("/jobs/7/client").status_code, 404)

    def test_a_demo_import_stays_with_that_visitor(self):
        visitor = self.site.demo()
        self.assertIn("Volt Electric", html(upload(visitor, jobs_file())))
        self.assertIn("Acme Homes", html(visitor.get("/work/jobs")))
        self.assertNotIn("Acme", html(self.site.demo().get("/work/jobs")))
        self.assertNotIn("Acme", html(self.pat.get("/work/jobs")))
        self.assertEqual(self.site.queue()["company"], "Summit Ridge Builders")

    def test_the_day_moves_on_by_itself(self):
        upload(self.pat, jobs_file())
        self.assertFalse(any(i["kindLabel"] == "Late" for i in self.site.queue()["items"]))
        self.site.clock += timedelta(days=3)
        morning = self.site.queue()
        self.assertEqual(morning["date"], "2027-02-13")
        self.assertTrue(any("behind" in i["title"] for i in morning["items"]))
        self.assertIn("Since yesterday", morning["brief"])

    def test_today_is_the_teams_day_not_the_servers(self):
        self.site.clock = datetime(2027, 2, 11, 3, 0, tzinfo=timezone.utc)  # 8 pm on the 10th in Denver
        upload(self.pat, jobs_file())
        self.assertEqual(self.site.queue()["date"], TODAY)

    def test_an_approval_stays_on_its_own_item_after_a_new_import(self):
        upload(self.pat, jobs_file())
        invoice = self.item("Invoice")
        post(self.pat, f"/work/items/{invoice['id']}/approve", seen="0")
        post(self.pat, f"/work/items/{self.item('Client update')['id']}/note", text="Call Jo first")
        # The insurance problem used to be first on the list. Without it every positional id would shift.
        fixed = openpyxl.load_workbook(io.BytesIO(jobs_file()))
        fixed["Subs"]["B2"] = "12/31/2027"
        out = io.BytesIO()
        fixed.save(out)
        self.site.clock += timedelta(days=1)
        upload(self.pat, out.getvalue())
        left = self.site.queue()["items"]
        self.assertNotIn(invoice["id"], [i["id"] for i in left])
        self.assertIn("Call Jo first", html(self.pat.get(f"/work/items/{self.item('Client update')['id']}")))
        self.assertIn("Cleared: Volt Electric insurance expired", self.site.queue()["brief"])

    def test_approved_money_never_comes_back_but_other_items_do(self):
        upload(self.pat, jobs_file())
        update = self.item("Client update")["id"]
        for kind in ("Invoice", "Client update"):
            post(self.pat, f"/work/items/{self.item(kind)['id']}/approve", seen="0")
        later = self.item("Insurance")["id"]
        post(self.pat, f"/work/items/{later}/later")
        self.assertNotIn(later, [i["id"] for i in self.site.queue()["items"]])
        self.assertNotIn("not billed", self.site.queue()["brief"])
        self.site.clock += timedelta(days=1)
        kinds = [i["kindLabel"] for i in self.site.queue()["items"]]
        self.assertIn("Insurance", kinds)
        self.assertNotIn("Client update", kinds)
        self.site.clock += timedelta(days=8)
        self.assertNotIn("Client update", [i["kindLabel"] for i in self.site.queue()["items"]])  # approved, but nobody has sent it
        update = f"/work/items/{update}"
        post(self.pat, f"{update}/sent")
        self.assertNotIn("Client update", [i["kindLabel"] for i in self.site.queue()["items"]])
        self.site.clock += timedelta(days=8)
        kinds = [i["kindLabel"] for i in self.site.queue()["items"]]
        self.assertIn("Client update", kinds)
        self.assertNotIn("Marked sent by", html(self.pat.get(update)))
        post(self.pat, f"{update}/approve", seen="0")
        self.assertIn("Mark as sent", html(self.pat.get(update)))  # last time's "sent" doesn't count for this one
        self.assertNotIn("Invoice", kinds)

    def test_undo_on_imported_jobs(self):
        upload(self.pat, jobs_file())
        invoice = self.item("Invoice")["id"]
        post(self.pat, f"/work/items/{invoice}/approve", seen="0")
        self.assertTrue(self.site.store.get("approvals")["live"][invoice]["lasts"])
        post(self.pat, f"/work/items/{invoice}/undo")
        self.assertIn(invoice, [i["id"] for i in self.site.queue()["items"]])
        self.assertNotIn("Already approved", self.item("Invoice")["why"])

    def test_an_unclear_slack_post_waits_for_a_person_and_yesterdays_brief_is_not_todays(self):
        upload(self.pat, jobs_file())
        nudge = self.item("Insurance")["id"]

        def silence(request):
            raise TimeoutError

        answer, self.site.slack.opener = self.site.slack.opener, silence
        post(self.pat, f"/work/items/{nudge}/approve", seen="0")
        token = self.token()
        self.pat.post("/api/approve", json={"id": "digest", "act": "approve"}, headers={"X-Form-Token": token})
        self.site.slack.opener = answer
        self.assertEqual(self.site.store.get("work")["live"]["digest"]["sending"]["on"], "2027-02-10")
        self.site.clock += timedelta(days=9)
        upload(self.pat, jobs_file())
        self.assertIn("This may already be in Slack", html(self.pat.get(f"/work/items/{nudge}")))

        def age(data):
            for item in (nudge, "digest"):
                data["work"]["live"][item]["sending"]["at"] = "2026-01-01T00:00:00+00:00"

        self.site.store.transact(age)
        post(self.pat, "/work/items/digest/posted")
        sent = self.pat.post("/api/approve", json={"id": "digest", "act": "approve"}, headers={"X-Form-Token": token}).get_json()
        self.assertEqual((sent["detail"], sent["on"]), ("Posted to Slack", "2027-02-19"))

    def token(self):
        with self.pat.session_transaction() as sess:
            return sess["csrf"]

    def test_a_changed_amount_is_a_new_decision_that_names_the_old_one(self):
        upload(self.pat, jobs_file())
        self.assertNotIn("Already approved", self.item("Invoice")["why"])
        post(self.pat, f"/work/items/{self.item('Invoice')['id']}/approve", seen="0")
        upload(self.pat, jobs_file(Contract=30000))
        self.assertEqual(self.item("Invoice")["amount"], 9000)
        self.assertIn("Already approved on this job: Invoice: Smith bath, Demo, $6,000 on 2027-02-10", self.item("Invoice")["why"])

    def test_one_demo_visitors_drafts_never_reach_another_or_the_team(self):
        visitor = self.site.demo()
        upload(visitor, jobs_file())
        nudge = next(i for i in visitor.get("/api/team").get_json()["queue"] if i["kindLabel"] == "Insurance")
        post(visitor, f"/work/items/{nudge['id']}/approve", seen="0")
        self.assertIn("Volt Electric", html(visitor.get("/api/slack/audit")))
        for other in (self.site.demo(), self.pat):
            self.assertNotIn("Volt", html(other.get("/api/slack/audit")))
        self.assertNotIn("Volt", json.dumps(self.site.store.get("slackLog", [])))

    def test_a_long_brief_is_split_for_slack(self):
        blocks = self.site.slack.build_payload("\n".join(["x" * 90] * 100), "c", "p")["blocks"][:-1]
        self.assertGreater(len(blocks), 1)
        self.assertTrue(all(len(b["text"]["text"]) <= 3000 for b in blocks))
        self.assertEqual("\n".join(b["text"]["text"] for b in blocks), "\n".join(["x" * 90] * 100))

    def test_a_bad_file_changes_nothing_and_says_why(self):
        upload(self.pat, jobs_file())
        response = upload(self.pat, jobs_file(Contract="lots"))
        self.assertEqual(response.status_code, 422)
        self.assertIn("Jobs, row 2: Contract: “lots” is not a number.", html(response))
        self.assertIn('value="Acme Homes"', html(response))
        self.assertEqual(self.site.queue()["company"], "Acme Homes")

    def test_a_failed_check_saves_nothing(self):
        with mock.patch.object(company.shutil, "which", return_value=None), mock.patch.object(company, "_sweeps", type(company._sweeps)()):
            response = upload(self.pat, jobs_file())
        self.assertEqual(response.status_code, 503)
        self.assertIn("Node.js", html(response))
        self.assertIsNone(self.site.store.get("company"))

    def test_undo_and_remove(self):
        upload(self.pat, jobs_file())
        upload(self.pat, jobs_file(**{"Job name": "Wrong file"}))
        self.assertIn("Wrong file", html(self.pat.get("/work/jobs")))
        post(self.pat, "/work/import/undo")
        self.assertIn("Smith bath", html(self.pat.get("/work/jobs")))
        self.assertIn("no earlier import", html(post(self.pat, "/work/import/undo")))
        self.assertIn("Tick the box", html(post(self.pat, "/work/import/remove")))
        self.assertIn("Smith bath", html(self.pat.get("/work/jobs")))
        post(self.pat, "/work/import/remove", sure="yes")
        self.assertIn("Rivera kitchen", html(self.pat.get("/work/jobs")))
        feed = html(self.pat.get("/work/activity"))
        for words in ("imported jobs", "undid an import", "removed the imported jobs"):
            self.assertIn(words, feed)

    def test_downloads(self):
        self.assertEqual(self.pat.get("/work/import/current.xlsx").status_code, 302)
        upload(self.pat, jobs_file())
        for name in ("template", "example", "current"):
            response = self.pat.get(f"/work/import/{name}.xlsx")
            self.assertIn("Jobs", openpyxl.load_workbook(io.BytesIO(response.data)).sheetnames, name)
        same, _ = read_workbook(response.data, "Acme Homes", TODAY)
        self.assertEqual(same["jobs"][0]["name"], "Smith bath")
        example = self.pat.get("/work/import/example.xlsx").data
        self.assertIn("Imported 10 jobs", html(upload(self.pat, example)))
        self.assertIn("Dried in is 6 days late", self.site.queue()["brief"])

    def test_who_may_import(self):
        self.assertEqual(self.site.app.test_client().post("/work/import").status_code, 302)
        self.assertIn("out of date", html(self.pat.post("/work/import", data={"csrf": "wrong"}, follow_redirects=True)))
        self.assertIsNone(self.site.store.get("company"))

        open_door = Site(env={"ALLOWED_EMAIL_DOMAINS": ""})
        pat = open_door.person()
        self.assertIn("Set ALLOWED_EMAILS", html(pat.get("/work/import")))
        upload(pat, jobs_file())
        self.assertIsNone(open_door.store.get("company"))

        roles = Site(env={"ADMIN_EMAILS": "boss@acme.example"})
        member = roles.person("Mel Ray")
        self.assertIn("can&#39;t import", html(upload(member, jobs_file())))
        self.assertIsNone(roles.store.get("company"))
        upload(roles.person("Boss Ray"), jobs_file())
        self.assertIsNotNone(roles.store.get("company"))
        self.assertEqual(member.get("/work/import/current.xlsx").status_code, 302)

    def test_an_oversized_upload_is_explained(self):
        self.assertIn("larger than 2 MB", html(upload(self.pat, b"a" * (MAX_BYTES + 200_000))))
        with self.pat.session_transaction() as sess:
            token = {"X-Form-Token": sess["csrf"]}
        self.assertEqual(self.pat.post("/api/approve", json={"id": "x" * 70_000}, headers=token).status_code, 413)  # only the import form takes files

    def test_slack_posts_the_teams_own_brief_once_a_day(self):
        upload(self.pat, jobs_file())
        send = lambda: self.site.app.test_client().post("/api/v1/brief/send", headers=MACHINE, json={}).get_json()  # noqa: E731
        self.assertEqual(send()["result"], "sent")
        self.assertIn("7 Smith bath", json.dumps(self.site.slack.audit[-1]["payload"]))
        self.assertEqual(send()["result"], "already-sent")
        self.site.clock += timedelta(days=1)
        self.assertEqual(send()["result"], "sent")

    def test_warns_when_the_host_forgets(self):
        self.assertIn("loses its saved data", html(Site(env={"RENDER": "true"}).person().get("/work/import")))
        self.assertNotIn("loses its saved data", html(self.pat.get("/work/import")))


class SavedImportTest(unittest.TestCase):
    def check(self, make):
        store = make()
        data = shift(sample(), 0)
        for n in range(3):
            company.save_import(store, {**data, "company": f"C{n}"}, file=f"{n}.xlsx", by="Pat", zone="America/Denver", notes=[], summary="", today="2027-02-10")
        again = make()  # after a restart
        record = again.get("company")
        self.assertEqual(again.blob(record["data"])["company"], "C2")
        self.assertTrue(company.undo_import(again, "Pat"))
        self.assertEqual(make().blob(make().get("company")["data"])["company"], "C1")
        company.remove_import(again, "Pat")
        self.assertIsNone(make().get("company"))
        return again, record

    def test_file(self):
        with tempfile.TemporaryDirectory() as folder:
            self.check(lambda: JsonStore(Path(folder) / "state.json"))
            self.assertEqual(list((Path(folder) / "imports").glob("*.json")), [])  # removing really deletes the data

    @unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "TEST_DATABASE_URL is not set")
    def test_postgres(self):
        url = os.environ["TEST_DATABASE_URL"]
        store, _ = self.check(lambda: PostgresStore(url))
        with store._row(lock=False):
            self.assertEqual(store._conn.execute("SELECT count(*) FROM benchmark_imports").fetchone()[0], 0)

    def test_yesterday_is_the_last_import_before_today(self):
        store = JsonStore(None)
        save = lambda name, today: company.save_import(store, {**sample(), "company": name}, file="f", by="Pat", zone="America/Denver", notes=[], summary="", today=today)  # noqa: E731
        before = lambda: (n := store.get("company")["before"]) and store.blob(n)["company"]  # noqa: E731
        save("mon", "2027-02-08")
        self.assertIsNone(before())
        save("tue", "2027-02-09")
        save("tue again", "2027-02-09")
        self.assertEqual(before(), "mon")
        save("wed", "2027-02-10")
        self.assertEqual(before(), "tue again")


if __name__ == "__main__":
    unittest.main()
