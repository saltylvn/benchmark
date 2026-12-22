import json
import os
import tempfile
import unittest
from pathlib import Path

from dashboard.app import create_app
from dashboard.slack import SlackConfig, SlackConnector
from dashboard.store import JsonStore, PostgresStore
from dashboard.tests.test_dashboard import RecordingOpener
from dashboard.workspace import KEEP_DAYS, Sandboxes, WorkError, Workspace, editable, is_mine, pick, role_of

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
        self.assertEqual(boxes.get("a").get("k"), 1)
        boxes.get("c")  # drops b, the least recently used
        self.assertEqual(boxes.get("a").get("k"), 1)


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
        self.assertEqual((store.get("work"), store.get("approvals"), store.get("members")), (None, None, None))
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
        import threading

        stores = [PostgresStore(self.url) for _ in range(4)]

        def work(store):
            for _ in range(25):
                store.append("log", 1)

        threads = [threading.Thread(target=work, args=(s,)) for s in stores]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(stores[0].get("log")), 100)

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
