import json
import os
import re
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
from pathlib import Path

from dashboard.app import create_app
from dashboard.slack import SlackConfig, SlackConnector
from dashboard.store import JsonStore, PostgresStore, StoreError
from dashboard.tests.test_dashboard import RecordingOpener
from dashboard.workspace import KEEP_ACTIVITY, KEEP_DAYS, MAX_SLACK, Sandboxes, WorkError, Workspace, editable, is_mine, pick, role_of

DAY = "2026-03-12"
ENV = {"DASHBOARD_SECRET": "x" * 32, "AUTOMATION_TOKEN": "t" * 40}
ITEM = {"id": "D1", "title": "Insurance", "owner": "maria", "kind": "slack", "subject": "S", "body": "Original"}
LIVE = SlackConfig(bot_token="xoxb", channel="C1", send_enabled=True)


class Team:
    """Two or more signed-in teammates on one app."""

    def __init__(self, env=None, slack=None, state_dir=None):
        self.slack = slack or SlackConnector(SlackConfig())
        self.app = create_app(env={**ENV, **(env or {})}, slack=self.slack, state_dir=state_dir, webhook_background=False)

    def person(self, name):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user"] = {"name": name, "email": f"{name.split()[0].lower()}@summit.example", "provider": "google", "providerLabel": "Google"}
        client.get("/work")
        return client

    def demo(self):
        client = self.app.test_client()
        client.get("/demo")
        client.get("/work")
        return client

    def saved(self, item="D1"):
        return self.app.extensions["store"].get("work", {}).get(DAY, {}).get(item, {})

    def approval(self, item="D1"):
        return self.app.extensions["store"].get("approvals", {}).get(DAY, {}).get(item)


def do(client, item, act, follow=True, **form):
    with client.session_transaction() as sess:
        token = sess["csrf"]
    return client.post(f"/work/items/{item}/{act}?view=all", data={"csrf": token, **form}, follow_redirects=follow)


def text(response):
    return response.get_data(as_text=True)


class RulesTest(unittest.TestCase):
    def test_roles(self):
        members = {"pat@x.example": {"role": "approver"}, "mal@x.example": {"role": "admin"}}
        self.assertEqual(role_of("pat@x.example", {}, {}), "approver")  # as before roles existed
        env = {"ADMIN_EMAILS": "Boss@x.example"}
        self.assertEqual(role_of("boss@X.example", env, {}), "admin")
        self.assertEqual(role_of("pat@x.example", env, members), "approver")
        self.assertEqual(role_of("new@x.example", env, members), "member")
        self.assertEqual(role_of("mal@x.example", env, members), "member")  # stored "admin" is never trusted

    def test_money_is_never_editable(self):
        self.assertTrue(editable(ITEM))
        self.assertFalse(editable({**ITEM, "kind": "invoice", "amount": 5}))
        self.assertFalse(editable({**ITEM, "amount": 5}))
        self.assertFalse(editable({**ITEM, "kind": "heads-up"}))

    def test_mine_follows_the_person_holding_it(self):
        me = {"key": "pat@x.example", "covers": "maria"}
        self.assertTrue(is_mine({"holder": "maria"}, me))
        self.assertTrue(is_mine({"holder": "pat@x.example"}, me))
        self.assertFalse(is_mine({"holder": "jordan"}, me))
        self.assertFalse(is_mine({"holder": None}, {"key": "p", "covers": None}))

    def test_search_needs_every_word(self):
        items = [{**ITEM, "holder": "maria", "state": "open", "jobName": "Hayes basement"}]
        me = {"key": "x", "covers": None}
        self.assertEqual(len(pick(items, me, "all", "open", "hayes INSUR")), 1)
        self.assertEqual(pick(items, me, "all", "open", "hayes roof"), [])
        self.assertEqual(pick(items, me, "all", "later", ""), [])

    def test_old_days_are_dropped(self):
        store = JsonStore(None)
        for d in range(1, KEEP_DAYS + 4):
            Workspace(store, f"2026-01-{d:02}").note(ITEM, "Pat", "hi")
        self.assertEqual(len(store.get("work")), KEEP_DAYS)
        self.assertNotIn("2026-01-01", store.get("work"))

    def test_sandboxes_are_private_and_bounded(self):
        boxes = Sandboxes(limit=2)
        boxes.get("a").set("k", 1)
        self.assertIsNone(boxes.get("b").get("k"))
        boxes.get("b").set("k", 2)
        self.assertEqual(boxes.get("a").get("k"), 1)
        boxes.get("c")  # drops b, the least recently used
        self.assertEqual(boxes.get("a").get("k"), 1)
        self.assertIsNone(boxes.get("b").get("k"))


class StoreTest(unittest.TestCase):
    def test_a_failed_change_leaves_nothing_behind(self):
        store = JsonStore(None)
        store.set("a", 1)

        def boom(data):
            data["a"] = 2
            raise WorkError("no")

        with self.assertRaises(WorkError):
            store.transact(boom)
        self.assertEqual(store.get("a"), 1)


    def test_threads_do_not_lose_each_others_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonStore(Path(tmp) / "state.json")
            threads = [threading.Thread(target=lambda: [store.append("log", 1) for _ in range(20)]) for _ in range(4)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            self.assertEqual(len(JsonStore(store.path).get("log")), 80)

    def test_a_damaged_file_is_set_aside_every_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            for bad in (b"[]", b"null", b"\xff\xfe", b'{"a": '):
                path.write_bytes(bad)
                with self.assertLogs("dashboard.store", "ERROR"):
                    self.assertEqual(JsonStore(path).read(), {})
            self.assertEqual(len(list(Path(tmp).glob("*.corrupt-*"))), 4)

    def test_an_unreadable_file_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text('{"a": 1}')
            with unittest.mock.patch.object(Path, "read_text", side_effect=PermissionError), self.assertRaises(StoreError):
                JsonStore(path)
            self.assertEqual(JsonStore(path).get("a"), 1)


class SharedWorkTest(unittest.TestCase):
    def setUp(self):
        self.team = Team()
        self.maria, self.renee = self.team.person("Maria Alvarez"), self.team.person("Renee Walsh")

    def test_every_page_renders(self):
        for path in ("/work", "/work?view=all&state=later", "/work?view=all&q=zzz", "/work/items/D3", "/work/items/day-maria", "/work/jobs", "/work/jobs?pm=renee", "/work/jobs/J-1050", "/work/people", "/work/activity"):
            self.assertEqual(self.maria.get(path).status_code, 200, path)
        for path in ("/work/items/nope", "/work/jobs/nope"):
            self.assertEqual(self.maria.get(path).status_code, 404, path)

    def test_signed_out_people_go_to_the_front_page(self):
        fresh = self.team.app.test_client()
        self.assertEqual(fresh.get("/work").headers["Location"], "/")
        self.assertEqual(fresh.post("/work/items/D1/approve").headers["Location"], "/")
        self.assertEqual(fresh.get("/api/work/version").status_code, 401)

    def test_a_note_and_a_handoff_reach_the_teammate(self):
        do(self.maria, "D1", "note", text="Luis says <b>Friday</b>")
        do(self.maria, "D1", "assign", to="renee@summit.example")
        page = text(self.renee.get("/work"))  # "My work" for Renee
        self.assertIn("/work/items/D1", page)
        page = text(self.renee.get("/work/items/D1"))
        self.assertIn("Luis says &lt;b&gt;Friday&lt;/b&gt;", page)
        self.assertIn("gave this to", text(self.renee.get("/work/activity")))

    def test_assigning_to_a_stranger_is_refused(self):
        self.assertIn("Pick someone on this team", text(do(self.maria, "D1", "assign", to="ghost@evil.example")))
        self.assertEqual(self.team.saved(), {})

    def test_version_changes_when_a_teammate_acts_and_only_then(self):
        def version():
            return self.renee.get("/api/work/version").get_json()["version"]

        before = version()
        self.assertEqual(version(), before)
        do(self.maria, "D1", "note", text="hi")
        self.assertNotEqual(version(), before)

    def test_later_and_reopen(self):
        do(self.maria, "D2", "later")
        self.assertIn("Tilewright", text(self.renee.get("/work?view=all&state=later")))
        do(self.renee, "D2", "reopen")
        self.assertIsNone(self.team.approval("D2"))

    def test_an_approval_cannot_be_reopened_moved_or_edited(self):
        do(self.maria, "D2", "approve", seen="0")
        do(self.renee, "D2", "reopen")
        self.assertIn("already approved", text(do(self.renee, "D2", "later")))
        self.assertIn("already approved", text(do(self.renee, "D2", "edit", body="New", seen="0")))
        self.assertEqual(self.team.approval("D2")["act"], "approve")

    def test_second_approver_is_told_who_was_first(self):
        do(self.maria, "D3", "approve", seen="0")
        self.assertIn("Maria Alvarez had already done this", text(do(self.renee, "D3", "approve", seen="0")))

    def test_forms_need_the_page_token(self):
        self.renee.post("/work/items/D1/note", data={"text": "x", "csrf": "forgéd"})
        self.assertEqual(self.team.saved(), {})

    def test_back_links_only_carry_known_filters(self):
        response = do(self.maria, "D1", "note", follow=False, text="x")
        self.assertTrue(response.headers["Location"].startswith("/work/items/D1?view=all"))
        page = text(self.maria.get("/work?view=//evil.example&state=nope"))
        self.assertNotIn("evil.example", page)


class EditTest(unittest.TestCase):
    def setUp(self):
        self.opener = RecordingOpener(*[json.dumps({"ok": True, "channel": "C1", "ts": "1", "team": "S", "user": "b"})] * 6)
        self.slack = SlackConnector(LIVE, opener=self.opener)
        self.team = Team(slack=self.slack)
        self.maria, self.renee = self.team.person("Maria Alvarez"), self.team.person("Renee Walsh")

    def posts(self):
        return [json.loads(r.data) for r in self.opener.requests if r.full_url.endswith("chat.postMessage")]

    def test_the_edited_words_are_what_slack_gets(self):
        do(self.renee, "D1", "edit", body="Certificate please, Luis.", seen="0")
        do(self.maria, "D1", "approve", seen="1")
        self.assertEqual(len(self.posts()), 1)
        self.assertIn("Certificate please, Luis.", self.posts()[0]["text"])

    def test_nobody_approves_words_they_have_not_read(self):
        do(self.renee, "D1", "edit", body="Changed", seen="0")
        self.assertIn("Renee Walsh changed this draft", text(do(self.maria, "D1", "approve", seen="0")))
        self.assertIsNone(self.team.approval())
        # The older page and the automation API carry the same check.
        self.maria.get("/")
        with self.maria.session_transaction() as sess:
            token = sess["csrf"]
        old = self.maria.post("/api/approve", json={"id": "D1", "act": "approve"}, headers={"X-Form-Token": token})
        self.assertEqual(old.status_code, 409)
        machine = {"Authorization": "Bearer " + ENV["AUTOMATION_TOKEN"]}
        body = {"id": "D1", "act": "approve", "by": {"name": "M", "email": "maria@summit.example"}}
        self.assertEqual(self.maria.post("/api/v1/approvals", json=body, headers=machine).status_code, 409)
        self.assertEqual(self.posts(), [])
        item = next(i for i in self.maria.get("/api/v1/queue", headers=machine).get_json()["items"] if i["id"] == "D1")
        self.assertEqual(self.maria.post("/api/v1/approvals", json={**body, "draftVersion": item["draftVersion"]}, headers=machine).status_code, 200)

    def test_the_overview_page_shows_the_edited_words(self):
        do(self.renee, "D1", "edit", body="Reworded by Renee", seen="0")
        page = text(self.maria.get("/"))
        self.assertIn("Reworded by Renee", page)
        self.assertIn('data-version="1"', page)

    def test_two_editors_cannot_overwrite_each_other(self):
        do(self.renee, "D1", "edit", body="Renee's", seen="0")
        self.assertIn("while you were editing", text(do(self.maria, "D1", "edit", body="Maria's", seen="0")))
        self.assertEqual(self.team.saved()["edit"]["body"], "Renee's")

    def test_restoring_makes_older_pages_out_of_date(self):
        do(self.renee, "D1", "edit", body="One", seen="0")
        do(self.renee, "D1", "restore", seen="1")
        self.assertNotIn("body", self.team.saved()["edit"])
        self.assertIn("changed this draft", text(do(self.maria, "D1", "approve", seen="1")))
        do(self.maria, "D1", "approve", seen="2")
        self.assertEqual(self.team.approval()["act"], "approve")

    def test_computed_amounts_are_locked(self):
        self.assertIn("amount is computed", text(do(self.maria, "D6", "edit", body="Pay $1,000,000", seen="0")))
        self.assertEqual(self.team.saved("D6"), {})

    def test_a_refused_post_is_reported_and_not_recorded(self):
        self.team.slack.opener = RecordingOpener(*[json.dumps({"ok": False, "error": "channel_not_found"})] * 2)
        self.assertIn("Slack did not accept", text(do(self.maria, "D1", "approve", seen="0")))
        self.assertIsNone(self.team.approval())


    def test_slack_drafts_stay_under_slacks_own_limit(self):
        self.assertIn("under 2,800", text(do(self.maria, "D1", "edit", body="x" * (MAX_SLACK + 1), seen="0")))
        self.assertEqual(self.team.saved(), {})

    def test_an_edit_clash_keeps_what_was_typed(self):
        do(self.renee, "D1", "edit", body="Renee's words", seen="0")
        response = do(self.maria, "D1", "edit", body="Maria's <own> words", seen="0")
        self.assertEqual(response.status_code, 409)
        page = text(response)
        self.assertIn("Renee&#39;s words", page)
        self.assertIn("Maria&#39;s &lt;own&gt; words</textarea>", page)
        self.assertIn("data-dirty", page)
        do(self.maria, "D1", "edit", body="Maria's <own> words", seen="1")  # saving again is a choice now
        self.assertEqual(self.team.saved()["edit"]["body"], "Maria's <own> words")

    def test_refused_words_are_handed_back(self):
        do(self.renee, "D1", "approve", seen="0")
        page = text(do(self.maria, "D1", "edit", body="Took me ten minutes", seen="0"))
        self.assertIn("was not saved", page)
        self.assertIn("Took me ten minutes</textarea>", page)
        self.assertIn("My long note</textarea>", text(do(self.maria, "D2", "note", text="My long note", stamp="old")))

    def test_putting_back_from_an_old_page_says_so(self):
        do(self.renee, "D1", "edit", body="One", seen="0")
        do(self.renee, "D1", "edit", body="Two", seen="1")
        page = text(do(self.maria, "D1", "restore", seen="1"))
        self.assertIn("nothing was put back", page)
        self.assertNotIn("data-dirty", page)

    def test_a_page_showing_something_else_cannot_act(self):
        page = text(self.maria.get("/work/items/D1"))
        shown = re.search(r'name="stamp" value="(\w+)"', page)[1]
        for act in ("approve", "later", "edit", "assign", "note"):
            self.assertIn("The list was updated", text(do(self.maria, "D2", act, seen="0", stamp=shown, body="x", text="x", to="jordan")), act)
        self.assertEqual((self.team.saved("D2"), self.team.approval("D2")), ({}, None))
        self.assertIn("Approved", text(do(self.maria, "D1", "approve", seen="0", stamp=shown)))
        # The overview page and the automation API send the same proof.
        machine = {"Authorization": "Bearer " + ENV["AUTOMATION_TOKEN"]}
        body = {"id": "D2", "act": "approve", "by": {"name": "M", "email": "maria@summit.example"}}
        self.assertEqual(self.maria.post("/api/v1/approvals", json={**body, "stamp": shown}, headers=machine).status_code, 409)
        self.assertIn(f'data-stamp="{shown}"', text(self.maria.get("/")))

    def test_the_automation_queue_carries_the_edited_words(self):
        do(self.renee, "D1", "edit", body="Reworded", seen="0")
        machine = {"Authorization": "Bearer " + ENV["AUTOMATION_TOKEN"]}
        item = next(i for i in self.maria.get("/api/v1/queue", headers=machine).get_json()["items"] if i["id"] == "D1")
        self.assertEqual((item["body"], item["draftVersion"]), ("Reworded", 1))

    def test_a_posted_message_cannot_be_undone(self):
        do(self.maria, "D1", "approve", seen="0")
        self.assertNotIn("/D1/undo", text(self.maria.get("/work/items/D1")))
        self.assertIn("already in Slack", text(do(self.maria, "D1", "undo")))
        self.assertEqual(self.team.approval()["act"], "approve")


class UnclearSlackTest(unittest.TestCase):
    """Slack took the message, or didn't: we never heard. It must not go out twice."""

    def setUp(self):
        self.posts = 0
        self.fail = TimeoutError()

        def opener(request):
            if request.full_url.endswith("chat.postMessage"):
                self.posts += 1
                if self.fail:
                    raise self.fail
            return RecordingOpener(json.dumps({"ok": True, "channel": "C1", "ts": "1", "team": "S", "user": "b"}))(request)

        self.team = Team(slack=SlackConnector(LIVE, opener=opener))
        self.maria = self.team.person("Maria Alvarez")

    def age_claim(self):
        self.team.app.extensions["store"].put_in(["work", DAY, "D1", "sending", "at"], "2026-03-12T07:00:00+00:00")

    def test_a_second_press_does_not_post_again(self):
        self.assertIn("may already be posted", text(do(self.maria, "D1", "approve", seen="0")))
        self.fail = None
        self.assertIn("may already be posted", text(do(self.maria, "D1", "approve", seen="0")))
        self.assertEqual(self.posts, 1)
        self.assertIsNone(self.team.approval())
        self.assertIn("This may already be in Slack", text(self.maria.get("/work/items/D1")))

    def test_it_was_posted(self):
        do(self.maria, "D1", "approve", seen="0")
        self.assertIn("half a minute", text(do(self.maria, "D1", "posted")))
        self.age_claim()
        do(self.maria, "D1", "posted")
        self.assertIn("confirmed by Maria", self.team.approval()["detail"])
        self.assertNotIn("sending", self.team.saved())
        self.assertEqual(self.posts, 1)

    def test_nothing_else_can_clear_the_hold(self):
        do(self.maria, "D1", "approve", seen="0")
        for act in ("later", "edit"):
            self.assertIn("may already be", text(do(self.maria, "D1", act, seen="0", body="new")), act)
        self.assertIn("sending", self.team.saved())
        self.assertNotIn("edit", self.team.saved())

    def test_only_the_first_answer_counts(self):
        do(self.maria, "D1", "approve", seen="0")
        self.age_claim()
        do(self.maria, "D1", "retry")
        page = text(do(self.team.person("Renee Walsh"), "D1", "posted"))
        self.assertIn("already settled", page)
        self.assertNotIn("Recorded as posted", page)

    def test_slacks_own_failure_codes_are_unclear_too(self):
        self.team.slack.opener = RecordingOpener(*[json.dumps({"ok": False, "error": "internal_error"})] * 4)
        self.assertIn("may already be posted", text(do(self.maria, "D1", "approve", seen="0")))

    def test_the_morning_brief_can_be_settled(self):
        self.maria.get("/")
        with self.maria.session_transaction() as sess:
            token = sess["csrf"]
        self.maria.post("/api/approve", json={"id": "digest", "act": "approve"}, headers={"X-Form-Token": token})
        self.assertIn("morning brief may already be in Slack", text(self.maria.get("/work")))
        self.team.app.extensions["store"].put_in(["work", DAY, "digest", "sending", "at"], "2026-03-12T07:00:00+00:00")
        do(self.maria, "digest", "posted")
        self.assertEqual(self.team.approval("digest")["act"], "approve")
        self.assertNotIn("may already be in Slack", text(self.maria.get("/work")))

    def test_a_scheduled_brief_is_not_repeated_after_an_unclear_answer(self):
        machine = {"Authorization": "Bearer " + ENV["AUTOMATION_TOKEN"]}
        self.assertEqual(self.maria.post("/api/v1/brief/send", json={}, headers=machine).status_code, 502)
        self.assertEqual(self.maria.post("/api/v1/brief/send", json={}, headers=machine).get_json()["result"], "already-sent")
        self.assertEqual(self.posts, 1)

    def test_it_was_not_posted(self):
        do(self.maria, "D1", "approve", seen="0")
        self.age_claim()
        do(self.maria, "D1", "retry")
        self.fail = None
        do(self.maria, "D1", "approve", seen="0")
        self.assertEqual((self.posts, self.team.approval()["act"]), (2, "approve"))

    def test_saving_fails_after_the_post(self):
        self.fail = None
        with unittest.mock.patch.object(Workspace, "decide", side_effect=StoreError("x")), self.assertLogs(self.team.app.logger, "ERROR"):
            self.assertEqual(do(self.maria, "D1", "approve", seen="0").status_code, 503)
        do(self.maria, "D1", "approve", seen="0")
        self.assertEqual(self.posts, 1)

    def test_a_clear_refusal_can_be_retried_at_once(self):
        self.fail = urllib.error.HTTPError("u", 429, "slow down", {}, None)
        self.assertIn("did not accept", text(do(self.maria, "D1", "approve", seen="0")))
        self.fail = None
        do(self.maria, "D1", "approve", seen="0")
        self.assertEqual(self.team.approval()["act"], "approve")


class AlertTest(unittest.TestCase):
    def setUp(self):
        self.team = Team()
        self.maria, self.renee = self.team.person("Maria Alvarez"), self.team.person("Renee Walsh")

    def unread(self, client, path="/work/activity"):
        found = re.search(r"<title>\((\d+)\)", text(client.get(path)))
        return int(found[1]) if found else 0

    def test_a_handoff_tells_the_person_and_carries_the_note(self):
        do(self.maria, "D1", "assign", to="renee@summit.example", note="Call <Luis> first")
        self.assertEqual((self.unread(self.renee), self.unread(self.maria)), (1, 0))
        self.assertIn("From Maria Alvarez", text(self.renee.get("/work")))
        page = text(self.renee.get("/work/items/D1"))
        self.assertIn("gave this to you", page)
        self.assertIn("Call &lt;Luis&gt; first", page)
        self.assertEqual(self.unread(self.renee), 0)  # opening the item reads it
        self.assertEqual(text(self.renee.get("/work/items/D1")).count("gave this to you"), 0)

    def test_a_background_refresh_reads_nothing(self):
        do(self.maria, "D1", "assign", to="renee@summit.example", note="CALL FIRST")
        do(self.maria, "D1", "note", text="and bring the file")
        self.renee.get("/work/items/D1", headers={"X-Live-Refresh": "1"})
        self.assertEqual(self.unread(self.renee), 2)
        self.assertIn("From Maria Alvarez", text(self.renee.get("/work")))  # the handoff outranks the later note
        banner = text(self.renee.get("/work/items/D1")).split('class="ws-sheet')[0]
        self.assertIn("CALL FIRST", banner)
        self.assertIn("bring the file", banner)

    def test_the_giver_hears_back(self):
        do(self.maria, "D1", "assign", to="renee@summit.example")
        do(self.renee, "D1", "approve", seen="0")
        self.assertEqual(self.unread(self.maria), 1)
        self.assertIn("approved this", text(self.maria.get("/work/activity")))

    def test_work_given_to_a_project_manager_reaches_who_covers_them(self):
        do(self.renee, "D1", "note", text="for the owner")  # D1 starts with a PM, not a signed-in person
        owner = next(i["owner"] for i in json.loads((Path(__file__).parents[1] / "data/snapshot.json").read_text())["portfolio"]["sweep"]["drafts"] if i["id"] == "D1")
        with self.maria.session_transaction() as sess:
            token = sess["csrf"]
        self.maria.post("/work/people/covers", data={"csrf": token, "pm": owner})
        self.assertEqual(self.unread(self.maria), 1)

    def test_mark_all_read(self):
        for item in ("D1", "D2"):
            do(self.maria, item, "assign", to="renee@summit.example")
        with self.renee.session_transaction() as sess:
            token = sess["csrf"]
        self.renee.post("/work/activity/read", data={"csrf": token})
        self.assertEqual(self.unread(self.renee), 0)
        do(self.maria, "D3", "assign", to="renee@summit.example")
        self.assertEqual(self.unread(self.renee), 1)

    def test_a_note_to_the_current_holder_is_kept(self):
        do(self.maria, "D1", "assign", to="renee@summit.example")
        do(self.maria, "D1", "assign", to="renee@summit.example", note="one more thing")
        self.assertEqual(self.team.saved()["log"][-1]["text"], "one more thing")
        self.assertIn("already has this", text(do(self.maria, "D1", "assign", to="renee@summit.example")))

    def test_the_activity_list_is_bounded(self):
        workspace = Workspace(JsonStore(None), DAY, "pat")
        for _ in range(KEEP_ACTIVITY + 5):
            workspace.record(ITEM, "Pat", "note", "x")
        self.assertEqual(len(workspace.activity()), KEEP_ACTIVITY)


class ToSendTest(unittest.TestCase):
    def setUp(self):
        self.team = Team()
        self.maria = self.team.person("Maria Alvarez")
        queue = json.loads((Path(__file__).parents[1] / "data/snapshot.json").read_text())["portfolio"]["sweep"]["drafts"]
        self.email = next(d["id"] for d in queue if d["kind"] == "email")

    def test_an_approved_email_waits_until_someone_says_it_went_out(self):
        self.assertIn("still has to be sent", text(do(self.maria, self.email, "approve", seen="0")))
        self.assertIn(f"/work/items/{self.email}", text(self.maria.get("/work?view=all&state=ready")))
        do(self.maria, self.email, "sent")
        self.assertNotIn(f"/work/items/{self.email}", text(self.maria.get("/work?view=all&state=ready")))
        self.assertIn("Marked sent by Maria", text(self.maria.get(f"/work/items/{self.email}")))

    def test_undo_steps_back_one_at_a_time(self):
        do(self.maria, self.email, "approve", seen="0")
        do(self.maria, self.email, "sent")
        self.assertIn("changed since", text(do(self.maria, self.email, "undo")))  # an old page can't skip a step
        do(self.maria, self.email, "unsent")
        self.assertIn("already back", text(do(self.maria, self.email, "unsent")))
        self.assertNotIn("sent", self.team.saved(self.email))
        self.assertIsNotNone(self.team.approval(self.email))
        do(self.maria, self.email, "undo")
        self.assertIsNone(self.team.approval(self.email))

    def test_only_an_approved_email_can_be_marked_sent(self):
        self.assertIn("Only an approved", text(do(self.maria, self.email, "sent")))
        self.assertIn("Only an approved", text(do(self.maria, "D1", "sent")))

    def test_an_approval_that_posted_nothing_says_so_and_can_be_undone(self):
        page = text(do(self.maria, "D1", "approve", seen="0"))
        self.assertIn("Nothing was posted", page)
        self.assertIn("See it or undo", page)
        do(self.maria, "D1", "undo")
        self.assertIsNone(self.team.approval())

    def test_a_demo_visitor_can_undo_too(self):
        demo = self.team.demo()
        do(demo, self.email, "approve", seen="0")
        do(demo, self.email, "undo")
        self.assertIn(f"/{self.email}/approve", text(demo.get(f"/work/items/{self.email}")))


class FindingWorkTest(unittest.TestCase):
    def setUp(self):
        self.team = Team()
        self.maria = self.team.person("Maria Alvarez")

    def test_search_reads_drafts_and_notes_and_points_to_the_right_list(self):
        do(self.maria, "D1", "note", text="ask about zebrawood")
        do(self.maria, "D1", "approve", seen="0")
        page = text(self.maria.get("/work?q=zebrawood"))
        self.assertIn("1 in the whole team's Done list", page)

    def test_a_job_page_tells_what_happened(self):
        page = text(self.maria.get("/work/items/D1"))
        job = re.search(r"/work/jobs/(J-\d+)", page)[1]
        do(self.maria, "D1", "note", text="left a voicemail")
        do(self.maria, "D1", "approve", seen="0")
        page = text(self.maria.get(f"/work/jobs/{job}"))
        self.assertIn("left a voicemail", page)
        self.assertIn("Approved by Maria Alvarez", page)

    def test_a_project_manager_is_offered_their_own_jobs(self):
        self.assertIn("Are you the Maria Alvarez", text(self.maria.get("/work")))
        with self.maria.session_transaction() as sess:
            token = sess["csrf"]
        response = self.maria.post("/work/people/covers", data={"csrf": token, "pm": "", "back": "work"})
        self.assertEqual(response.headers["Location"], "/work")
        self.assertNotIn("Are you the", text(self.maria.get("/work")))  # "No" is remembered


class BadInputTest(unittest.TestCase):
    def test_odd_requests_are_refused_not_errors(self):
        team = Team()
        maria = team.person("Maria Alvarez")
        machine = {"Authorization": "Bearer " + ENV["AUTOMATION_TOKEN"]}
        self.assertEqual(maria.post("/api/v1/approvals", json=["x"], headers=machine).status_code, 400)
        self.assertEqual(maria.post("/api/v1/approvals", json={"by": "Maria"}, headers=machine).status_code, 400)
        self.assertEqual(maria.get("/api/v1/queue", headers={"Authorization": "Bearer t\u00e9"}).status_code, 401)
        self.assertEqual(maria.post("/api/approve", json={}, headers={"X-Form-Token": "\u00e9"}).status_code, 400)
        self.assertEqual(maria.post("/logout", data={"csrf": "\u00e9"}).status_code, 302)
        self.assertEqual(maria.get("/work").status_code, 200)
        do(maria, "D1", "note", text="a\x00b")
        self.assertEqual(team.saved()["log"][0]["text"], "ab")


class RoleTest(unittest.TestCase):
    def setUp(self):
        self.team = Team(env={"ADMIN_EMAILS": "maria@summit.example", "ALLOWED_EMAIL_DOMAINS": "summit.example"})
        self.maria, self.renee = self.team.person("Maria Alvarez"), self.team.person("Renee Walsh")

    def set_role(self, client, email, role):
        with client.session_transaction() as sess:
            token = sess["csrf"]
        return client.post("/work/people/role", data={"csrf": token, "email": email, "role": role}, follow_redirects=True)

    def test_a_member_prepares_but_cannot_approve_anywhere(self):
        self.assertNotIn("/D1/approve", text(self.renee.get("/work/items/D1")))
        do(self.renee, "D1", "edit", body="Prepared", seen="0")
        self.assertIn("Your role can prepare", text(do(self.renee, "D1", "approve", seen="1")))
        machine = {"Authorization": "Bearer " + ENV["AUTOMATION_TOKEN"]}
        body = {"id": "D2", "act": "approve", "by": {"name": "R", "email": "renee@summit.example"}}
        self.assertEqual(self.renee.post("/api/v1/approvals", json=body, headers=machine).status_code, 403)
        self.assertIsNone(self.team.approval())

    def test_an_admin_promotes_and_a_member_cannot(self):
        self.assertIn("Only an admin", text(self.set_role(self.renee, "renee@summit.example", "approver")))
        self.assertIn("cannot", text(self.renee.get("/work/people")))
        self.set_role(self.maria, "renee@summit.example", "approver")
        do(self.renee, "D1", "approve", seen="0")
        self.assertEqual(self.team.approval()["by"], "Renee Walsh")

    def test_admin_cannot_be_granted_in_the_app(self):
        self.assertIn("ADMIN_EMAILS", text(self.set_role(self.maria, "renee@summit.example", "admin")))
        self.assertIn("ADMIN_EMAILS", text(self.set_role(self.maria, "maria@summit.example", "member")))

    def test_a_member_sees_who_can_approve(self):
        page = text(self.renee.get("/work/items/D1"))
        self.assertRegex(page, r"Maria Alvarez \(can approve\)")
        self.assertIn("Needs an approver", text(self.renee.get("/")))
        self.assertNotIn('data-act="approve"', text(self.renee.get("/")))

    def test_a_member_cannot_undo_an_approval(self):
        do(self.maria, "D1", "approve", seen="0")
        self.assertIn("Only someone who can approve", text(do(self.renee, "D1", "undo")))
        self.assertIsNotNone(self.team.approval())

    def test_people_off_the_sign_in_list_get_no_work(self):
        self.team.app.extensions["store"].put_in(["members", "ex@gmail.com"], {"name": "Ex Teammate"})
        self.assertNotIn("Ex Teammate", text(self.maria.get("/work/people")))
        self.assertIn("Pick someone", text(do(self.maria, "D1", "assign", to="ex@gmail.com")))

    def test_leaving_the_sign_in_list_ends_the_session(self):
        outsider = self.team.app.test_client()
        with outsider.session_transaction() as sess:
            sess["user"] = {"name": "Ex", "email": "ex@gmail.com", "provider": "google", "providerLabel": "Google"}
        self.assertEqual(outsider.get("/work").headers["Location"], "/")
        self.assertIn("View the demo", text(outsider.get("/")))


class DemoTest(unittest.TestCase):
    def test_demo_work_is_private_and_never_shared(self):
        team = Team()
        one, two = team.demo(), team.demo()
        do(one, "D1", "note", text="only mine")
        do(one, "D1", "edit", body="Demo edit", seen="0")
        do(one, "D1", "approve", seen="1")
        do(one, "D2", "later")
        self.assertIn("only mine", text(one.get("/work/items/D1")))
        self.assertIn("Tilewright", text(one.get("/work?view=all&state=later")))
        do(one, "D2", "reopen")
        self.assertNotIn("Tilewright", text(one.get("/work?view=all&state=later")))
        self.assertNotIn("only mine", text(two.get("/work/items/D1")))
        store = team.app.extensions["store"]
        self.assertEqual((store.get("work"), store.get("approvals"), store.get("members"), store.get("slackLog")), (None,) * 4)
        self.assertEqual(two.get("/api/slack/audit").get_json(), [])
        self.assertIn("Demo edit", text(one.get("/api/slack/audit")))
        self.assertNotIn("Demo viewer", text(team.person("Maria Alvarez").get("/work/activity")))

    def test_demo_people_page_lists_no_real_teammates(self):
        team = Team()
        team.person("Maria Realname")
        self.assertNotIn("Realname", text(team.demo().get("/work/people")))


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to test the Postgres store")
class PostgresTest(unittest.TestCase):
    def setUp(self):
        self.url = os.environ["TEST_DATABASE_URL"]
        store = PostgresStore(self.url)
        store.transact(lambda data: data.clear())

    def test_team_work_survives_a_restart_with_no_disk(self):
        first = Team(env={"DATABASE_URL": self.url})
        do(first.person("Maria Alvarez"), "D1", "note", text="keep me")
        do(first.person("Maria Alvarez"), "D2", "approve", seen="0")
        again = Team(env={"DATABASE_URL": self.url})
        self.assertIn("keep me", text(again.person("Renee Walsh").get("/work/items/D1")))
        self.assertEqual(again.approval("D2")["by"], "Maria Alvarez")

    def test_writers_do_not_lose_each_others_changes(self):
        stores = [PostgresStore(self.url) for _ in range(4)]

        def work(store):
            for _ in range(25):
                store.append("log", 1)

        threads = [threading.Thread(target=work, args=(s,)) for s in stores]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(stores[0].get("log")), 100)

    def test_a_stuck_lock_fails_fast_and_reads_go_on(self):
        store, other = PostgresStore(self.url), PostgresStore(self.url)
        other._conn.execute("SELECT data FROM benchmark_state FOR UPDATE")
        started = time.monotonic()
        with self.assertRaises(StoreError):
            store.set("a", 1)
        self.assertLess(time.monotonic() - started, 8)
        other._conn.rollback()
        store.set("a", 1)
        self.assertEqual(other.get("a"), 1)

    def test_two_servers_post_an_approval_once(self):
        opener = RecordingOpener(*[json.dumps({"ok": True, "channel": "C1", "ts": "1", "team": "S", "user": "b"})] * 8)
        teams = [Team(env={"DATABASE_URL": self.url}, slack=SlackConnector(LIVE, opener=opener)) for _ in range(2)]
        people = [t.person(n) for t, n in zip(teams, ("Maria Alvarez", "Renee Walsh"), strict=True)]
        threads = [threading.Thread(target=do, args=(p, "D1", "approve", False), kwargs={"seen": "0"}) for p in people]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(r.full_url.endswith("chat.postMessage") for r in opener.requests), 1)

    def test_reconnects_after_the_database_drops_the_connection(self):
        store, other = PostgresStore(self.url), PostgresStore(self.url)
        store.set("a", 1)
        pid = store._conn.info.backend_pid
        other._conn.execute("SELECT pg_terminate_backend(%s)", (pid,))
        other._conn.commit()
        store.append("log", "once")
        self.assertEqual((store.get("a"), store.get("log")), (1, ["once"]))

    def test_an_unreachable_database_is_explained(self):
        team = Team(env={"DATABASE_URL": self.url})
        maria = team.person("Maria Alvarez")
        store = team.app.extensions["store"]
        store._conn.close()
        store._url = "postgresql://postgres@127.0.0.1:1/none"
        with self.assertLogs(team.app.logger, "ERROR"):
            response = maria.get("/work")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("127.0.0.1", text(response))

    def test_a_failed_change_rolls_back(self):
        store = PostgresStore(self.url)

        def boom(data):
            data["a"] = 2
            raise WorkError("no")

        with self.assertRaises(WorkError):
            store.transact(boom)
        self.assertIsNone(store.get("a"))


class FileRestartTest(unittest.TestCase):
    def test_team_work_survives_a_restart_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            do(Team(state_dir=Path(tmp)).person("Maria Alvarez"), "D1", "note", text="keep me")
            self.assertIn("keep me", text(Team(state_dir=Path(tmp)).person("Renee Walsh").get("/work/items/D1")))
