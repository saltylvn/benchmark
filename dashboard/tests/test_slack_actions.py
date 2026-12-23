"""Approve and Later buttons in Slack. No network: Slack is faked and requests are signed with a test secret."""

import hashlib
import hmac
import json
import threading
import time
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timezone

from dashboard.app import create_app
from dashboard.slack import SlackConfig, SlackConnector
from dashboard.slack_actions import CARDS, card, signed_by_slack
from dashboard.tests.test_automation import Response, bearer, TOKEN
from dashboard.tests.test_import import jobs_file, upload
from dashboard.workspace import WorkError, Workspace

SECRET = "slack-signing-secret"
DAY = "2026-03-12"
PEOPLE = {
    "UPAT": {"real_name": "Pat Lee", "profile": {"email": "pat@summit.example"}},
    "UBOSS": {"real_name": "Boss <!channel>", "profile": {"email": "boss@summit.example"}},
    "UOUT": {"real_name": "Out Sider", "profile": {"email": "out@elsewhere.example"}},
    "UFAKE": {"real_name": "Pat Lee", "team_id": "T-OTHER", "profile": {"email": "pat@summit.example"}},
    "USTRANGER": {"real_name": "Pat Lee", "is_stranger": True, "profile": {"email": "pat@summit.example"}},
    "UGONE": {"real_name": "Pat Lee", "deleted": True, "profile": {"email": "pat@summit.example"}},
    "UBOT": {"real_name": "Pat Lee", "is_bot": True, "profile": {"email": "pat@summit.example"}},
    "UUNSURE": {"real_name": "Pat Lee", "is_email_confirmed": False, "profile": {"email": "pat@summit.example"}},
    "UNOMAIL": {"real_name": "No Mail", "profile": {}},
}


class FakeSlack:
    """Answers like the Web API and remembers every call by method."""

    def __init__(self):
        self.calls = []
        self.fail = {}

    def __call__(self, request, timeout=None):
        method = request.full_url.rsplit("/", 1)[-1]
        if request.headers["Content-type"].startswith("application/json"):
            body = json.loads(request.data)
        else:
            body = dict(urllib.parse.parse_qsl(request.data.decode()))
        self.calls.append((method, body))
        if method in self.fail:
            if isinstance(self.fail[method], Exception):
                raise self.fail[method]
            return self.reply({"ok": False, "error": self.fail[method]})
        if method == "auth.test":
            return self.reply({"ok": True, "team": "Summit", "team_id": "T1", "user": "benchmark"})
        if method == "users.info":
            # Like Slack, ignore a JSON body: this method only reads form fields.
            if not request.headers["Content-type"].startswith("application/x-www-form-urlencoded") or body.get("user") not in PEOPLE:
                return self.reply({"ok": False, "error": "user_not_found"})
            return self.reply({"ok": True, "user": {"id": body["user"], "team_id": "T1", **PEOPLE[body["user"]]}})
        return self.reply({"ok": True, "channel": "C1", "ts": f"{len(self.calls)}.0"})

    @staticmethod
    def reply(data):
        return Response(json.dumps(data).encode())

    def of(self, method):
        return [body for name, body in self.calls if name == method]


def signature(body, ts, secret=SECRET):
    return "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()


class Channel:
    """A Slack channel with the morning brief and its buttons already posted."""

    def __init__(self, env=None, config=None, post=True, background=False, **more):
        self.slack = FakeSlack()
        settings = {"bot_token": "xoxb-test", "channel": "C1", "send_enabled": True, "signing_secret": SECRET, **(config or {})}
        self.connector = SlackConnector(SlackConfig(**settings), opener=self.slack)
        base = {"AUTOMATION_TOKEN": TOKEN, "ALLOWED_EMAIL_DOMAINS": "summit.example", "PUBLIC_URL": "https://bench.example"}
        self.app = create_app(env={**base, **(env or {})}, slack=self.connector, webhook_background=background, **more)
        self.client = self.app.test_client()
        self.store = self.app.extensions["store"]
        if post:
            self.brief = self.client.post("/api/v1/brief/send", headers=bearer(), json={})
        self.cards = [b for b in self.slack.of("chat.postMessage") if b.get("thread_ts")]

    def button(self, item, act="approve", cards=None):
        for message in reversed(cards or self.cards):
            for b in buttons(message):
                if b["action_id"] == f"benchmark_{act}" and json.loads(b["value"])["id"] == item:
                    return message, b
        raise AssertionError(f"no {act} button for {item}")

    def press(self, item="D1", act="approve", who="UPAT", pressed=None, **send):
        message, b = pressed or self.button(item, act)
        payload = {
            "type": "block_actions",
            "team": {"id": "T1"},
            "user": {"id": who, "team_id": "T1"},
            "container": {"type": "message", "message_ts": "55.5", "thread_ts": "1.0", "channel_id": "C1"},
            "channel": {"id": "C1"},
            "message": {"text": message["text"], "blocks": message["blocks"]},
            "actions": [{"type": "button", "action_id": b["action_id"], "value": b["value"]}],
        }
        return self.deliver(payload, **send)

    def deliver(self, payload, ts=None, sig=None):
        body = urllib.parse.urlencode({"payload": json.dumps(payload)})
        ts = ts or str(int(time.time()))
        headers = {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig or signature(body, ts)}
        return self.client.post("/slack/actions", data=body, headers=headers, content_type="application/x-www-form-urlencoded")

    def approval(self, item="D1"):
        return self.store.get("approvals", {}).get(DAY, {}).get(item)

    def posted(self):
        """Top-level channel posts after the brief: what an approval really sent."""
        return [b for b in self.slack.of("chat.postMessage") if not b.get("thread_ts")][1:]

    def whispers(self):
        return [b["text"] for b in self.slack.of("chat.postEphemeral")]

    def reword(self, body, item="D1", by="Renee"):
        source = {"id": item, "title": "t", "owner": "maria", "kind": "slack", "subject": "S", "body": "original"}
        seen = self.store.get("work", {}).get(DAY, {}).get(item, {}).get("edit", {}).get("version", 0)
        Workspace(self.store, DAY).edit(source, by, "", body, seen)


def buttons(message):
    return [e for b in message["blocks"] if b["type"] == "actions" for e in b["elements"]]


def words(message):
    return json.dumps(message["blocks"], ensure_ascii=False)


class SignatureTest(unittest.TestCase):
    def test_matches_the_worked_example_in_slacks_docs(self):
        body = (
            "token=xyzz0WbapA4vBCDEFasx0q6G&team_id=T1DC2JH3J&team_domain=testteamnow&channel_id=G8PSS9T3V&channel_name=foobar"
            "&user_id=U2CERLKJA&user_name=roadrunner&command=%2Fwebhook-collect&text=&response_url=https%3A%2F%2Fhooks.slack.com"
            "%2Fcommands%2FT1DC2JH3J%2F397700885554%2F96rGlfmibIGlgcZRskXaIFfN&trigger_id=398738663015.47445629121.803a0bc887a14d10d2c447fce8b6703c"
        )
        sig = "v0=a2114d57b48eac39b9ad189dd8316235a7b4a8d21a10bd27519666489c69b503"
        key = "8f742231b10e8888abcd99yyyzzz85a5"
        self.assertTrue(signed_by_slack(key, "1531420618", body.encode(), sig, now=1531420700))
        self.assertFalse(signed_by_slack(key, "1531420618", body.encode() + b"x", sig, now=1531420700))
        self.assertFalse(signed_by_slack(key, "1531420618", body.encode(), sig, now=1531420618 + 301))

    def test_unsigned_old_and_forged_requests_change_nothing(self):
        c = Channel()
        stale = str(int(time.time()) - 600)
        for send in ({"sig": "v0=nope"}, {"sig": "v0=é"}, {"ts": stale}, {"ts": "soon"}):
            self.assertEqual(c.press(**send).status_code, 401)
        self.assertEqual(c.client.post("/slack/actions").status_code, 401)
        self.assertIsNone(c.approval())

    def test_a_signed_request_that_is_not_a_button_is_ignored(self):
        c = Channel()
        for payload in ({}, [], {"type": "view_submission"}, {"type": "block_actions", "actions": []}, {"type": "block_actions", "actions": [{"action_id": "other"}]}, {"type": "block_actions", "actions": [{"action_id": "benchmark_approve", "value": "[]"}]}):
            self.assertEqual(c.deliver(payload).status_code, 200)
        self.assertEqual(c.slack.of("chat.update"), [])


class CardsTest(unittest.TestCase):
    def test_the_brief_is_followed_by_its_most_urgent_items_in_its_thread(self):
        c = Channel()
        self.assertEqual(c.brief.get_json()["result"], "sent")
        self.assertEqual(len(c.cards), CARDS)
        self.assertEqual({m["thread_ts"] for m in c.cards}, {"1.0"})
        brief = c.slack.of("chat.postMessage")[0]
        self.assertIn("thread", brief["text"])
        self.assertFalse(buttons(brief))
        self.assertEqual([b["action_id"] for b in buttons(c.cards[0])], ["benchmark_approve", "benchmark_later"])

    def test_a_card_shows_the_whole_draft_and_links_to_the_item(self):
        c = Channel()
        message, _ = c.button("D1")
        self.assertIn("we need a current certificate of insurance before Thu, Mar 12", words(message))
        self.assertIn("https://bench.example/work/items/D1", words(message))

    def test_decided_items_get_no_card(self):
        c = Channel()
        second = next(json.loads(b["value"])["id"] for m in c.cards for b in buttons(m) if '"D1"' not in b["value"])
        c.press("D1")
        c.press(second, "later")
        c.client.post("/api/v1/brief/send", headers=bearer(), json={"force": True})
        again = [b for b in c.slack.of("chat.postMessage") if b.get("thread_ts")][CARDS:]
        ids = {json.loads(b["value"])["id"] for m in again for b in buttons(m)}
        self.assertEqual(len(again), CARDS)
        self.assertFalse(ids & {"D1", second})

    def test_no_buttons_without_every_setting(self):
        for config in ({"signing_secret": ""}, {"send_enabled": False}, {"bot_token": "", "webhook_url": "https://hooks.slack.com/x"}):
            with self.subTest(config):
                c = Channel(config=config, post=False)
                self.assertIsNone(c.app.extensions["after_brief"])
                self.assertEqual(c.deliver({"type": "block_actions"}).status_code, 503)

    def test_a_card_slack_refuses_does_not_undo_the_brief(self):
        c = Channel(post=False)
        real = c.slack.__call__

        def flaky(request, timeout=None):
            if b"thread_ts" in request.data:
                raise urllib.error.URLError("down")
            return real(request)

        c.connector.opener = flaky
        self.assertEqual(c.client.post("/api/v1/brief/send", headers=bearer(), json={}).get_json()["result"], "sent")
        self.assertEqual([r["result"] for r in c.connector.audit], ["sent"] + ["error"] * CARDS)

    def test_long_drafts_are_split_and_nothing_is_cut(self):
        item = {"id": "D1", "kind": "email", "kindLabel": "Email", "title": "T <!channel>", "why": "", "to": "a@b.example", "subject": "S", "body": "x" * 2990 + "é" * 1010, "action": "Approve email", "draftVersion": 0, "state": "open", "record": None}
        message = card(item, DAY, "")
        plain = [b["text"]["text"] for b in message["blocks"] if b["type"] == "section" and b["text"]["type"] == "plain_text"]
        self.assertEqual("".join(plain), item["body"])
        self.assertLessEqual(max(map(len, plain)), 3000)
        self.assertNotIn("<!channel>", words(message))

    def test_a_warning_at_the_end_of_a_long_reason_is_shown(self):
        item = {"id": "D5", "kind": "invoice", "kindLabel": "Invoice", "title": "Bill it", "why": "y" * 3500 + " Already approved: $900.", "body": "b", "action": "Approve invoice", "draftVersion": 0, "state": "open", "record": None}
        self.assertIn("Already approved: $900.", words(card(item, DAY, "")))

    def test_approving_the_brief_in_the_app_posts_buttons_too(self):
        c = Channel(post=False)
        c.client.post("/api/v1/approvals", headers=bearer(), json={"id": "digest", "act": "approve", "by": {"name": "Pat", "email": "pat@summit.example"}})
        self.assertEqual(sum(1 for b in c.slack.of("chat.postMessage") if b.get("thread_ts")), CARDS)


class PressTest(unittest.TestCase):
    def test_approve_posts_once_names_the_person_and_closes_the_card(self):
        c = Channel()
        response = c.press("D1")
        self.assertEqual((response.status_code, response.get_data()), (200, b""))
        self.assertEqual((c.approval()["by"], c.approval()["act"], c.approval()["via"]), ("Pat Lee", "approve", "slack"))
        self.assertEqual(len(c.posted()), 1)
        self.assertIn("pat@summit.example", json.dumps(c.posted()[0]))
        update = c.slack.of("chat.update")[0]
        self.assertEqual((update["channel"], update["ts"]), ("C1", "55.5"))
        self.assertIn("Approved by Pat Lee", words(update))
        self.assertEqual(buttons(update), [])

    def test_slack_gets_its_answer_before_the_work_is_done(self):
        c = Channel()
        button = c.button("D1")
        live = Channel(post=False, background=True)
        asked, release, answered = threading.Event(), threading.Event(), threading.Event()
        person = live.connector.person
        live.connector.person = lambda uid: (asked.set(), release.wait(5), person(uid))[-1]
        live.connector.update = lambda *a: answered.set()
        self.assertEqual(live.press(pressed=button).status_code, 200)
        self.assertTrue(asked.wait(5))
        self.assertIsNone(live.approval())
        release.set()
        self.assertTrue(answered.wait(5))
        self.assertEqual(live.approval()["by"], "Pat Lee")

    def test_a_second_press_posts_nothing_and_keeps_the_first_name(self):
        c = Channel()
        c.press("D1")
        c.press("D1", who="UBOSS")
        self.assertEqual(c.approval()["by"], "Pat Lee")
        self.assertEqual(len(c.posted()), 1)
        self.assertIn("Approved by Pat Lee", words(c.slack.of("chat.update")[-1]))

    def test_later_can_still_be_approved_from_the_same_card(self):
        c = Channel()
        c.press("D1", "later")
        update = c.slack.of("chat.update")[0]
        self.assertEqual(c.approval()["act"], "skip")
        self.assertEqual(c.posted(), [])
        self.assertIn("Moved to later by Pat Lee", words(update))
        self.assertEqual([b["action_id"] for b in buttons(update)], ["benchmark_approve"])
        c.press(pressed=c.button("D1", cards=[update]))
        self.assertEqual(c.approval()["act"], "approve")

    def test_an_approved_item_that_changed_since_just_shows_the_approval(self):
        c = Channel()
        message, b = c.button("D1")
        c.press("D1")
        c.press(pressed=(message, {**b, "value": json.dumps({**json.loads(b["value"]), "stamp": "old", "shown": "old"})}))
        self.assertEqual(c.whispers(), [])
        self.assertIn("Approved by Pat Lee", words(c.slack.of("chat.update")[-1]))

    def test_later_after_an_approval_changes_nothing(self):
        c = Channel()
        c.press("D1")
        c.press("D1", "later")
        self.assertEqual(c.approval()["act"], "approve")
        self.assertEqual(buttons(c.slack.of("chat.update")[-1]), [])

    def test_an_edited_draft_is_refused_until_the_new_words_are_on_the_card(self):
        c = Channel()
        c.reword("Send it by noon")
        c.press("D1")
        self.assertIsNone(c.approval())
        update = c.slack.of("chat.update")[0]
        self.assertIn("Send it by noon", words(update))
        self.assertIn("changed", c.whispers()[0])
        c.press(pressed=c.button("D1", cards=[update]))
        self.assertEqual(c.approval()["act"], "approve")
        self.assertIn("Send it by noon", c.posted()[0]["text"])

    def test_an_edit_landing_mid_press_is_refused(self):
        c = Channel()
        original = c.connector.person
        c.connector.person = lambda uid: (original(uid), c.reword("Sneaky"))[0]
        c.press("D1")
        self.assertIsNone(c.approval())
        self.assertIn("Sneaky", words(c.slack.of("chat.update")[0]))

    def test_a_card_from_another_day_never_touches_todays_item(self):
        c = Channel()
        message, b = c.button("D1")
        old = {**b, "value": json.dumps({**json.loads(b["value"]), "day": "2026-03-11"})}
        c.press(pressed=(message, old))
        self.assertIsNone(c.approval())
        self.assertEqual(buttons(c.slack.of("chat.update")[0]), [])

    def test_an_item_no_longer_on_the_list_is_closed(self):
        c = Channel()
        message, b = c.button("D1")
        c.press(pressed=(message, {**b, "value": json.dumps({**json.loads(b["value"]), "id": "D999"})}))
        self.assertEqual(buttons(c.slack.of("chat.update")[0]), [])
        self.assertIsNone(c.approval("D999"))

    def test_a_failed_post_is_not_an_approval_and_can_be_retried(self):
        c = Channel()
        c.slack.fail["chat.postMessage"] = "channel_not_found"
        c.press("D1")
        self.assertIsNone(c.approval())
        self.assertIn("did not accept", c.whispers()[0])
        c.slack.fail.clear()
        c.press("D1")
        self.assertEqual(c.approval()["act"], "approve")

    def test_an_approval_stands_when_the_card_cannot_be_updated(self):
        c = Channel()
        c.slack.fail["chat.update"] = "message_not_found"
        with self.assertLogs(c.app.logger, "WARNING"):
            self.assertEqual(c.press("D1").status_code, 200)
        self.assertEqual(c.approval()["act"], "approve")

    def test_an_unexpected_failure_tells_the_person(self):
        c = Channel()

        def boom(uid):
            raise WorkError("secret detail")

        c.connector.person = boom
        with self.assertLogs(c.app.logger, "ERROR"):
            self.assertEqual(c.press("D1").status_code, 200)
        self.assertIn("Check it in Benchmark", c.whispers()[0])
        self.assertNotIn("secret detail", c.whispers()[0])

    def test_an_approved_email_that_still_has_to_be_sent_has_no_buttons(self):
        c = Channel()
        c.press("D12")
        self.assertEqual(c.approval("D12")["act"], "approve")
        update = c.slack.of("chat.update")[0]
        self.assertIn("Approved by Pat Lee", words(update))
        self.assertEqual(buttons(update), [])
        old_card = c.button("D12")
        c.press(pressed=old_card)
        self.assertEqual(buttons(c.slack.of("chat.update")[-1]), [])
        self.assertEqual(c.whispers(), [])

    def test_only_a_slack_post_is_called_final(self):
        c = Channel()
        final = {i: "can't be undone" in c.button(i)[1]["confirm"]["text"]["text"] for i in ("D1", "D12")}
        self.assertEqual(final, {"D1": True, "D12": False})

    def test_an_unclear_answer_from_slack_holds_the_item(self):
        c = Channel()
        c.slack.fail["chat.postMessage"] = TimeoutError("slow")
        c.press("D1")
        c.slack.fail.clear()
        self.assertIsNone(c.approval())
        self.assertIn("may already be posted", c.whispers()[0])
        update = c.slack.of("chat.update")[0]
        self.assertIn("may already be in Slack", words(update))
        self.assertEqual(buttons(update), [])
        posts = len(c.posted())
        c.press("D1")
        self.assertEqual(len(c.posted()), posts)
        c.client.post("/api/v1/brief/send", headers=bearer(), json={"force": True})
        again = [b for b in c.slack.of("chat.postMessage") if b.get("thread_ts")][CARDS:]
        self.assertNotIn("D1", {json.loads(b["value"])["id"] for m in again for b in buttons(m)})

    def test_an_item_undone_on_the_website_can_be_approved_again(self):
        c = Channel()
        c.press("D12")
        c.store.transact(lambda data: data["approvals"][DAY].pop("D12"))
        c.press("D12")
        self.assertEqual(c.approval("D12")["act"], "approve")

    def test_heads_ups_have_a_button_and_send_nothing(self):
        c = Channel(post=False)
        items = c.client.get("/api/v1/queue", headers=bearer()).get_json()["items"]
        drafts = {i["id"]: {"act": "skip", "by": "Pat", "at": "", "detail": ""} for i in items if i["kind"] != "heads-up"}
        c.store.put_in(["approvals", DAY], drafts)
        c.client.post("/api/v1/brief/send", headers=bearer(), json={})
        c.cards = [b for b in c.slack.of("chat.postMessage") if b.get("thread_ts")]
        first = buttons(c.cards[0])[0]
        self.assertEqual(first["text"]["text"], "Mark handled")
        heads_up = json.loads(first["value"])["id"]
        c.press(heads_up)
        self.assertIn("Handled by Pat Lee", words(c.slack.of("chat.update")[0]))
        self.assertEqual(c.approval(heads_up)["act"], "approve")
        self.assertEqual(c.posted(), [])


class ImportedJobsTest(unittest.TestCase):
    """The same buttons on a team's own jobs, whose approvals are kept under "live" and not a date."""

    def setUp(self):
        self.c = Channel(post=False, now=lambda: datetime(2027, 2, 10, 16, 0, tzinfo=timezone.utc))
        self.pat = self.c.app.test_client()
        with self.pat.session_transaction() as sess:
            sess["user"] = {"name": "Pat Lee", "email": "pat@summit.example", "provider": "google", "providerLabel": "Google"}
        self.pat.get("/work")
        upload(self.pat, jobs_file())
        self.c.client.post("/api/v1/brief/send", headers=bearer(), json={})
        self.c.cards = [b for b in self.c.slack.of("chat.postMessage") if b.get("thread_ts")]

    def first(self, label):
        return next((m, b) for m in self.c.cards for b in buttons(m) if b["text"]["text"] == label)

    def live(self):
        return self.c.store.get("approvals", {}).get("live", {})

    def test_an_invoice_is_approved_under_its_own_id(self):
        message, button = self.first("Approve invoice")
        self.assertIn("$6,000", words(message))
        self.c.press(pressed=(message, button))
        record = self.live()[json.loads(button["value"])["id"]]
        self.assertEqual((record["act"], record["by"], record["amount"]), ("approve", "Pat Lee", 6000))
        self.assertEqual(self.c.whispers(), [])
        self.assertEqual(buttons(self.c.slack.of("chat.update")[0]), [])

    def test_a_changed_amount_is_refused_and_redrawn(self):
        pressed = self.first("Approve invoice")
        upload(self.pat, jobs_file(Contract=30000))
        self.c.press(pressed=pressed)
        self.assertEqual(self.live(), {})
        self.assertEqual(len(self.c.whispers()), 1)

    def test_a_press_on_the_sample_after_an_import_changes_nothing(self):
        sample = Channel().button("D1")
        self.c.press(pressed=sample)
        self.assertEqual(self.live(), {})
        self.assertIn("no longer on today's list", self.c.whispers()[0])


class WhoTest(unittest.TestCase):
    def test_only_confirmed_people_from_this_workspace_on_the_list(self):
        c = Channel()
        for who in ("UOUT", "UFAKE", "USTRANGER", "UGONE", "UBOT", "UUNSURE", "UNOMAIL", "UNKNOWN"):
            for act in ("approve", "later"):
                with self.subTest(who=who, act=act):
                    before = len(c.whispers())
                    c.press("D1", act, who=who)
                    self.assertIsNone(c.approval())
                    self.assertEqual(len(c.whispers()), before + 1)
        self.assertEqual(c.slack.of("chat.postEphemeral")[0]["user"], "UOUT")
        self.assertEqual(c.slack.of("chat.postEphemeral")[0]["thread_ts"], "1.0")
        self.assertEqual(c.slack.of("chat.update"), [])
        self.assertEqual(c.store.get("members", {}), {})

    def test_a_missing_scope_says_what_to_fix(self):
        c = Channel()
        c.slack.fail["users.info"] = "missing_scope"
        c.press("D1")
        self.assertIn("users:read.email", c.whispers()[0])

    def test_roles_decide_who_approves(self):
        c = Channel(env={"ADMIN_EMAILS": "boss@summit.example"})
        c.press("D1")
        self.assertIsNone(c.approval())
        self.assertIn("approver", c.whispers()[0])
        self.assertIn("pat@summit.example", c.store.get("members"))  # so an admin can now make them an approver
        Workspace(c.store, DAY).set_role("pat@summit.example", "approver")
        c.press("D1")
        self.assertEqual(c.approval()["by"], "Pat Lee")

    def test_a_member_can_move_an_item_to_later(self):
        c = Channel(env={"ADMIN_EMAILS": "boss@summit.example"})
        c.press("D1", "later")
        self.assertEqual(c.approval()["act"], "skip")

    def test_names_cannot_ping_the_channel(self):
        c = Channel()
        c.press("D1", "later", who="UBOSS")
        self.assertNotIn("<!channel>", words(c.slack.of("chat.update")[0]))


if __name__ == "__main__":
    unittest.main()
