"""Один підсумок зустрічі в Slack, його відновлення і впорядковані оновлення (issue #13).

Тести працюють із запущеною локальною базою (make up) і несправжнім Slack,
чиї відповіді задає сам тест: успіх, явна відмова, втрачена відповідь на
першу публікацію, недоступність. Посилання на задачі Linear фіксовані, поки
воркер Linear не підключено до конвеєра.

Запуск: python3 -m unittest discover -s tests -p 'test_slack_recovery.py'
"""
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from fixture import reference_payload  # noqa: E402
from replay import query  # noqa: E402
import slack_worker  # noqa: E402
from slack_worker import SlackRejected, SlackTimeout, SlackUnavailable  # noqa: E402

CHANNEL = "C0TESTCHAN"  # синтетичний приватний канал
LINKS = [{"action_id": "missing-documents", "identifier": "FLY-6",
          "url": "https://linear.app/test/issue/FLY-6", "due_on": "2026-11-27"}]
MORE_LINKS = LINKS + [{"action_id": "reconcile-balances", "identifier": "FLY-7",
                       "url": "https://linear.app/test/issue/FLY-7", "due_on": None}]


def database_available():
    try:
        return query("SELECT 1;") == "1"
    except (OSError, subprocess.CalledProcessError):
        return False


def sql(text, **variables):
    options = []
    for name, value in variables.items():
        options += ["-v", f"{name}={value}"]
    return query(text, *options)


def new_meeting():
    """Зберігає копію еталонної зустрічі з унікальним ID і повертає її meeting_id."""
    payload = reference_payload()
    payload["meeting_id"] = "test-slack-" + uuid.uuid4().hex[:12]
    sql("SELECT meeting_app.replay_fixture(:'p'::jsonb);",
        p=json.dumps(payload, ensure_ascii=False))
    return payload["meeting_id"]


def request(mid, links=LINKS, pending=1, channel=CHANNEL, max_attempts=3):
    """Просить опублікувати актуальний підсумок; повертає номер версії вмісту."""
    return int(sql("SELECT meeting_app.request_slack_recap(:'m', :'c', :'l'::jsonb, :'r'::int, :'n'::int);",
                   m=mid, c=channel, l=json.dumps(links), r=pending, n=max_attempts))


def recap(mid):
    row = sql("SELECT row_to_json(r) FROM meeting_app.slack_recaps r WHERE meeting_id = :'m';", m=mid)
    return json.loads(row) if row else None


def outcomes(mid):
    rows = sql("""SELECT coalesce(json_agg(outcome ORDER BY event_id), '[]')
                  FROM meeting_app.slack_recap_attempts WHERE meeting_id = :'m';""", m=mid)
    return json.loads(rows)


class FakeSlack:
    """Несправжній Slack: канал зі списком повідомлень і сценарій відповідей.

    Кроки post/update: ok, lost (повідомлення є, відповідь загублено),
    timeout (запит не дійшов), rejected (Slack відмовив).
    Кроки find: real (відповісти за станом каналу), unavailable.
    """

    def __init__(self, post=(), update=(), find=()):
        self.post_script, self.update_script, self.find_script = list(post), list(update), list(find)
        self.messages = {}  # ts -> {"channel", "text", "meeting_id"}
        self.posts, self.updates, self.finds = [], [], []

    @staticmethod
    def _step(script):
        return script.pop(0) if script else "ok"

    def post_message(self, channel, text, meeting_id):
        self.posts.append(text)
        step = self._step(self.post_script)
        if step == "timeout":
            raise SlackTimeout("request timed out before reaching Slack")
        if step == "rejected":
            raise SlackRejected("not_in_channel")
        ts = f"1796248380.{len(self.messages) + 1:06d}"
        self.messages[ts] = {"channel": channel, "text": text, "meeting_id": meeting_id}
        if step == "lost":
            raise SlackTimeout("response lost after Slack accepted chat.postMessage")
        return ts

    def update_message(self, channel, ts, text):
        self.updates.append(text)
        step = self._step(self.update_script)
        if step == "timeout":
            raise SlackTimeout("request timed out before reaching Slack")
        if step == "rejected":
            raise SlackRejected("message_not_found")
        self.messages[ts]["text"] = text
        if step == "lost":
            raise SlackTimeout("response lost after Slack accepted chat.update")
        return ts

    def find_recap(self, channel, meeting_id):
        self.finds.append(meeting_id)
        if self.find_script and self.find_script.pop(0) == "unavailable":
            raise SlackUnavailable("Slack returned 503")
        for ts, message in self.messages.items():
            if message["channel"] == channel and message["meeting_id"] == meeting_id:
                return ts
        return None

    def text(self, ts):
        return self.messages[ts]["text"]


def run(slack, mid, worker="worker-a", lease_seconds=30):
    return slack_worker.run_once(slack, worker, meeting_id=mid, lease_seconds=lease_seconds)


@unittest.skipUnless(database_available(), "потрібна запущена локальна база (make up)")
class RecapPostingTest(unittest.TestCase):
    def test_first_post_stores_channel_and_timestamp(self):
        mid = new_meeting()
        self.assertEqual(request(mid), 1)
        slack = FakeSlack()
        result = run(slack, mid)
        self.assertEqual(result["status"], "posted")
        row = recap(mid)
        self.assertEqual((row["channel"], row["ts"], row["status"], row["posted_revision"]),
                         (CHANNEL, result["ts"], "posted", 1))
        text = slack.text(row["ts"])
        for part in (mid, "Звітуємо щотижня.", "<https://linear.app/test/issue/FLY-6|FLY-6>",
                     "до 27.11", "Чекає на тімліда: 1"):
            self.assertIn(part, text)
        self.assertEqual(outcomes(mid), ["posted"])

    def test_unchanged_request_posts_nothing_new(self):
        mid = new_meeting()
        request(mid)
        slack = FakeSlack()
        run(slack, mid)
        self.assertEqual(request(mid), 1, "той самий вміст не створює нової версії")
        self.assertIsNone(run(slack, mid))
        self.assertEqual((len(slack.posts), len(slack.updates)), (1, 0))

    def test_changed_content_edits_the_same_message(self):
        mid = new_meeting()
        request(mid)
        slack = FakeSlack()
        first = run(slack, mid)["ts"]
        self.assertEqual(request(mid, links=MORE_LINKS, pending=0), 2)
        result = run(slack, mid)
        self.assertEqual((result["status"], result["ts"]), ("posted", first))
        self.assertEqual(len(slack.posts), 1, "один підсумок на зустріч")
        self.assertEqual(len(slack.messages), 1)
        self.assertIn("Чекає на тімліда: 0", slack.text(first))
        self.assertIn("FLY-7", slack.text(first))
        self.assertEqual(recap(mid)["posted_revision"], 2)
        self.assertEqual(outcomes(mid), ["posted", "updated"])

    def test_channel_cannot_change_for_a_meeting(self):
        mid = new_meeting()
        request(mid)
        with self.assertRaises(subprocess.CalledProcessError):
            request(mid, channel="C0OTHER")
        self.assertEqual(recap(mid)["channel"], CHANNEL)


@unittest.skipUnless(database_available(), "потрібна запущена локальна база (make up)")
class RecapRecoveryTest(unittest.TestCase):
    def test_explicit_rejection_is_visible_and_not_retried(self):
        mid = new_meeting()
        request(mid)
        slack = FakeSlack(post=["rejected"])
        self.assertEqual(run(slack, mid)["status"], "failed")
        row = recap(mid)
        self.assertEqual((row["status"], row["ts"]), ("failed", None))
        self.assertIn("not_in_channel", row["last_error"])
        self.assertIsNone(run(slack, mid))
        self.assertEqual(len(slack.posts), 1)
        self.assertEqual(slack.finds, [], "явна відмова означає, що повідомлення немає")

    def test_lost_first_post_is_found_by_meeting_reference(self):
        mid = new_meeting()
        request(mid)
        slack = FakeSlack(post=["lost"])
        self.assertEqual(run(slack, mid)["status"], "uncertain")
        self.assertIsNone(recap(mid)["ts"])
        result = run(slack, mid)
        self.assertEqual(result["status"], "posted")
        self.assertEqual(len(slack.posts), 1, "другого підсумку немає")
        self.assertEqual(slack.finds, [mid])
        self.assertEqual(recap(mid)["ts"], next(iter(slack.messages)))
        self.assertEqual(outcomes(mid), ["timeout", "found"])

    def test_confirmed_absence_posts_again(self):
        mid = new_meeting()
        request(mid)
        slack = FakeSlack(post=["timeout", "ok"])
        run(slack, mid)
        self.assertEqual(run(slack, mid)["status"], "posted")
        self.assertEqual((len(slack.posts), len(slack.messages)), (2, 1))
        self.assertEqual(outcomes(mid), ["timeout", "absent", "posted"])

    def test_inaccessible_lookup_never_posts_again(self):
        mid = new_meeting()
        request(mid)
        slack = FakeSlack(post=["lost"], find=["unavailable", "unavailable"])
        run(slack, mid)
        for _ in range(2):
            self.assertEqual(run(slack, mid)["status"], "uncertain")
        self.assertEqual(len(slack.posts), 1, "без підтвердження відсутності не публікуємо")
        self.assertEqual(run(slack, mid)["status"], "posted")
        self.assertEqual(len(slack.messages), 1)
        self.assertEqual(outcomes(mid), ["timeout", "inaccessible", "inaccessible", "found"])

    def test_found_first_post_with_older_content_is_updated(self):
        mid = new_meeting()
        request(mid, pending=1)
        slack = FakeSlack(post=["lost"])
        run(slack, mid)
        self.assertEqual(request(mid, pending=0), 2)
        self.assertEqual(run(slack, mid)["status"], "queued", "знайдено версію 1, а актуальна 2")
        row = recap(mid)
        self.assertEqual((row["posted_revision"], row["revision"]), (1, 2))
        self.assertEqual(run(slack, mid)["status"], "posted")
        self.assertEqual((len(slack.posts), len(slack.messages)), (1, 1))
        self.assertIn("Чекає на тімліда: 0", slack.text(row["ts"]))
        self.assertEqual(outcomes(mid), ["timeout", "found", "updated"])

    def test_queue_tables_change_only_through_functions(self):
        mid = new_meeting()
        request(mid)
        for statement in (
                "INSERT INTO meeting_app.slack_recap_attempts (meeting_id, revision, attempt_no, worker_id, outcome)"
                " VALUES (:'m', 1, 0, 'w', 'posted');",
                "UPDATE meeting_app.slack_recaps SET status = 'posted', ts = '1.1' WHERE meeting_id = :'m';",
                "DELETE FROM meeting_app.slack_recaps WHERE meeting_id = :'m';"):
            with self.subTest(statement), self.assertRaises(subprocess.CalledProcessError):
                sql(statement, m=mid)
        self.assertEqual(recap(mid)["status"], "queued")

    def test_failed_update_is_retried_on_the_same_message(self):
        mid = new_meeting()
        request(mid)
        slack = FakeSlack(update=["lost"])
        ts = run(slack, mid)["ts"]
        request(mid, pending=0)
        self.assertEqual(run(slack, mid)["status"], "uncertain")
        self.assertEqual(run(slack, mid)["status"], "posted")
        self.assertEqual((len(slack.posts), len(slack.updates)), (1, 2))
        self.assertIn("Чекає на тімліда: 0", slack.text(ts))
        self.assertEqual(slack.finds, [], "відомий ts не потребує пошуку")

    def test_exhausted_attempts_end_as_failed(self):
        mid = new_meeting()
        request(mid, max_attempts=2)
        slack = FakeSlack(post=["timeout", "timeout"])
        run(slack, mid)
        run(slack, mid)
        self.assertEqual(run(slack, mid)["status"], "failed")
        self.assertEqual(len(slack.posts), 2)
        self.assertIn("2 attempts", recap(mid)["last_error"])

    def test_slack_recovery_keeps_existing_issue_links(self):
        mid = new_meeting()
        request(mid, links=MORE_LINKS)
        slack = FakeSlack(post=["lost"])
        run(slack, mid)
        run(slack, mid)
        row = recap(mid)
        self.assertEqual(row["content"]["links"], MORE_LINKS)
        text = slack.text(row["ts"])
        for link in MORE_LINKS:
            self.assertIn(f"<{link['url']}|{link['identifier']}>", text)


@unittest.skipUnless(database_available(), "потрібна запущена локальна база (make up)")
class RecapOrderingTest(unittest.TestCase):
    def test_concurrent_workers_cannot_claim_the_same_recap(self):
        mid = new_meeting()
        request(mid)
        results = {}

        def slow_claim():
            results["a"] = sql("""BEGIN;
                SELECT meeting_app.claim_slack_recap('worker-a', 30, :'m');
                SELECT pg_sleep(2);
                COMMIT;""", m=mid)

        holder = threading.Thread(target=slow_claim)
        holder.start()
        time.sleep(1)
        results["b_during"] = sql("SELECT meeting_app.claim_slack_recap('worker-b', 30, :'m');", m=mid)
        holder.join()
        results["b_after"] = sql("SELECT meeting_app.claim_slack_recap('worker-b', 30, :'m');", m=mid)
        self.assertIn(mid, results["a"])
        self.assertEqual((results["b_during"], results["b_after"]), ("", ""))
        self.assertEqual(recap(mid)["claimed_by"], "worker-a")

    def test_newer_request_during_a_post_is_applied_next(self):
        mid = new_meeting()
        request(mid, pending=1)
        slack = FakeSlack()

        class RequestsDuringPost(FakeSlack):
            def post_message(inner, channel, text, meeting_id):
                request(mid, links=MORE_LINKS, pending=0)  # голова затвердила ще одну задачу
                return slack.post_message(channel, text, meeting_id)

        self.assertEqual(run(RequestsDuringPost(), mid)["status"], "queued",
                         "опубліковано версію 1, версія 2 чекає в черзі")
        row = recap(mid)
        self.assertEqual((row["posted_revision"], row["revision"], row["status"]), (1, 2, "queued"))
        ts = row["ts"]
        self.assertEqual(run(slack, mid)["status"], "posted")
        self.assertIn("Чекає на тімліда: 0", slack.text(ts))
        self.assertEqual(recap(mid)["posted_revision"], 2)

    def test_stale_worker_cannot_leave_an_older_recap_in_place(self):
        mid = new_meeting()
        request(mid, pending=1)
        slack = FakeSlack()
        ts = run(slack, mid)["ts"]
        request(mid, pending=2)
        stale = {}

        class SlowSlack(FakeSlack):
            """Воркер A застряг перед chat.update, поки його оренда спливала."""
            def update_message(inner, channel, ts_, text):
                stale["text"] = text
                time.sleep(1.5)
                request(mid, pending=0)                    # тим часом з'явився новіший вміст
                self.assertEqual(run(slack, mid, worker="worker-b")["status"], "posted")
                return slack.update_message(channel, ts_, text)  # запізніле застаріле оновлення

        result = run(SlowSlack(), mid, worker="worker-a", lease_seconds=1)
        self.assertEqual(result["status"], "stale")
        self.assertIn("Чекає на тімліда: 2", stale["text"])
        self.assertIn("Чекає на тімліда: 2", slack.text(ts), "Slack на мить показує застаріле")
        self.assertEqual(recap(mid)["status"], "queued", "застаріле оновлення помічено")
        self.assertEqual(run(slack, mid, worker="worker-b")["status"], "posted")
        self.assertIn("Чекає на тімліда: 0", slack.text(ts))
        row = recap(mid)
        self.assertEqual((row["posted_revision"], row["revision"], row["status"]), (3, 3, "posted"))
        self.assertIn("stale", outcomes(mid))


class SlackClientTest(unittest.TestCase):
    """Розбір відповідей справжнього Slack Web API без мережі."""

    @staticmethod
    def canned(*responses):
        """Транспорт, що по черзі повертає (status, body) або кидає мережеву помилку."""
        queue, sent = list(responses), []

        def transport(method, payload):
            sent.append((method, payload))
            response = queue.pop(0)
            if isinstance(response, Exception):
                raise response
            status, body = response
            return status, json.dumps(body).encode()

        transport.sent = sent
        return transport

    def client(self, transport):
        return slack_worker.SlackClient("xoxb-test", transport=transport)

    def test_recap_names_the_person_and_the_task(self):
        link = {"identifier": "FLY-6", "url": "https://linear.app/x", "due_on": "2026-11-27",
                "owner": "Ігор", "description": "Надіслати акт"}
        text = slack_worker.recap_text("m-1", {"decisions": [], "links": [link], "pending_reviews": 0})
        self.assertIn("• *Ігор:* Надіслати акт <https://linear.app/x|FLY-6> до 27.11", text)

    def test_recap_text_escapes_slack_control_characters(self):
        text = slack_worker.recap_text("m-1", {
            "decisions": ["Ціна < 5% & без <!channel>"],
            "links": [{"identifier": "A&B", "url": "https://linear.app/x?a=1&b=2", "due_on": None}],
            "pending_reviews": 0})
        self.assertIn("• Ціна &lt; 5% &amp; без &lt;!channel&gt;", text)
        self.assertIn("<https://linear.app/x?a=1&amp;b=2|A&amp;B>", text)
        self.assertNotIn("<!channel>", text)

    def test_post_sends_meeting_reference_and_returns_ts(self):
        transport = self.canned((200, {"ok": True, "ts": "1796.1"}))
        self.assertEqual(self.client(transport).post_message(CHANNEL, "hi", "m-1"), "1796.1")
        method, payload = transport.sent[0]
        self.assertEqual(method, "chat.postMessage")
        self.assertEqual(payload["metadata"], {"event_type": "post_meeting_recap",
                                               "event_payload": {"meeting_id": "m-1"}})

    def test_definite_errors_are_rejections(self):
        for body in ({"ok": False, "error": "not_in_channel"},
                     {"ok": False, "error": "invalid_auth"},
                     {"ok": False, "error": "message_not_found"}):
            with self.subTest(body), self.assertRaises(SlackRejected):
                self.client(self.canned((200, body))).update_message(CHANNEL, "1.1", "hi")

    def test_unknown_outcomes_are_timeouts(self):
        for response in (TimeoutError("timed out"), (500, {}), (429, {}),
                         (200, {"ok": False, "error": "internal_error"})):
            with self.subTest(response), self.assertRaises(SlackTimeout):
                self.client(self.canned(response)).post_message(CHANNEL, "hi", "m-1")

    def test_find_matches_meeting_reference_in_history(self):
        history = {"ok": True, "messages": [
            {"ts": "1.1", "metadata": {"event_type": "post_meeting_recap", "event_payload": {"meeting_id": "m-0"}}},
            {"ts": "1.2", "metadata": {"event_type": "post_meeting_recap", "event_payload": {"meeting_id": "m-1"}}},
            {"ts": "1.3", "text": "unrelated"}],
            "has_more": False}
        transport = self.canned((200, history))
        self.assertEqual(self.client(transport).find_recap(CHANNEL, "m-1"), "1.2")
        method, payload = transport.sent[0]
        self.assertEqual((method, payload["channel"], payload["include_all_metadata"]),
                         ("conversations.history", CHANNEL, True))

    def test_find_pages_through_history_and_confirms_absence(self):
        transport = self.canned(
            (200, {"ok": True, "messages": [{"ts": "1.1"}], "has_more": True,
                   "response_metadata": {"next_cursor": "c2"}}),
            (200, {"ok": True, "messages": [], "has_more": False}))
        self.assertIsNone(self.client(transport).find_recap(CHANNEL, "m-1"))
        self.assertEqual(transport.sent[1][1]["cursor"], "c2")

    def test_find_without_an_answer_is_inaccessible(self):
        for response in (TimeoutError("timed out"), (503, {}), (429, {}),
                         (200, {"ok": False, "error": "missing_scope"})):
            with self.subTest(response), self.assertRaises(SlackUnavailable):
                self.client(self.canned(response)).find_recap(CHANNEL, "m-1")


if __name__ == "__main__":
    unittest.main()
