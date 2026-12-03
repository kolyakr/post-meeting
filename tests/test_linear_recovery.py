"""Черга доставки в Linear і відновлення після невизначеного створення (issue #12).

Тести працюють із запущеною локальною базою (make up) і несправжнім Linear,
чиї відповіді задає сам тест: успіх, втрачена відповідь, падіння воркера,
недоступність, відмова.

Запуск: python3 -m unittest discover -s tests -p 'test_linear_recovery.py'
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
import linear_worker  # noqa: E402
from linear_worker import LinearRejected, LinearTimeout, LinearUnavailable  # noqa: E402

TEAM = "00000000-0000-4000-8000-0000000000aa"       # синтетична команда Linear
ASSIGNEE = "00000000-0000-4000-8000-0000000000bb"   # синтетичний користувач Linear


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
    """Зберігає копію еталонної зустрічі з унікальним ID і повертає (meeting_id, part_id)."""
    payload = reference_payload()
    payload["meeting_id"] = "test-linear-" + uuid.uuid4().hex[:12]
    sql("SELECT meeting_app.replay_fixture(:'p'::jsonb);",
        p=json.dumps(payload, ensure_ascii=False))
    return payload["meeting_id"], payload["part_id"]


def enqueue(mid, pid, action_id, owner_id="olena", team=TEAM, assignee=ASSIGNEE, max_attempts=3):
    return sql("SELECT meeting_app.approve_and_enqueue(:'m', :'p', :'a', :'o', :'t', :'u', :'n'::int);",
               m=mid, p=pid, a=action_id, o=owner_id, t=team, u=assignee, n=max_attempts)


def delivery(mid, action_id="missing-documents"):
    row = sql("""SELECT row_to_json(d) FROM meeting_app.linear_deliveries d
                 WHERE meeting_id = :'m' AND action_id = :'a';""", m=mid, a=action_id)
    return json.loads(row) if row else None


def attempts(mid, action_id="missing-documents"):
    rows = sql("""SELECT coalesce(json_agg(l.outcome ORDER BY l.event_id), '[]')
                  FROM meeting_app.linear_delivery_attempts l
                  JOIN meeting_app.linear_deliveries d USING (issue_uuid)
                  WHERE d.meeting_id = :'m' AND d.action_id = :'a';""", m=mid, a=action_id)
    return json.loads(rows)


class WorkerCrash(Exception):
    """Воркер «помер» одразу після того, як Linear прийняв issueCreate."""


class FakeLinear:
    """Несправжній Linear. Сценарій задається списками кроків для create і find.

    Кроки create: ok, lost (issue створено, відповідь загублено), crash (issue
    створено, воркер упав), timeout (запит не дійшов), rejected (Linear відмовив).
    Кроки find: real (відповісти за станом), unavailable (перевірка неможлива).
    """

    def __init__(self, create=(), find=()):
        self.create_script, self.find_script = list(create), list(find)
        self.issues, self.create_calls, self.find_calls = {}, [], []

    def create_issue(self, issue):
        self.create_calls.append(issue)
        step = self.create_script.pop(0) if self.create_script else "ok"
        if step == "timeout":
            raise LinearTimeout("request timed out before reaching Linear")
        if step == "rejected":
            raise LinearRejected("assignee is not a member of the team")
        if step == "duplicate":
            # Інший воркер уже створив issue з цим UUID, тож Linear відмовляє.
            self.issues.setdefault(issue["id"], {"identifier": "TST-9",
                                                 "url": "https://linear.app/test/issue/TST-9"})
            raise LinearRejected("an issue with this id already exists")
        number = len(self.issues) + 1
        self.issues[issue["id"]] = {"identifier": f"TST-{number}",
                                    "url": f"https://linear.app/test/issue/TST-{number}"}
        if step == "lost":
            raise LinearTimeout("response lost after Linear accepted issueCreate")
        if step == "crash":
            raise WorkerCrash()
        return self.issues[issue["id"]]

    def find_issue(self, issue_id):
        self.find_calls.append(issue_id)
        step = self.find_script.pop(0) if self.find_script else "real"
        if step == "unavailable":
            raise LinearUnavailable("Linear returned 503")
        return self.issues.get(issue_id)


def run(client, mid, worker="worker-a", lease_seconds=30):
    return linear_worker.run_once(client, worker, meeting_id=mid, lease_seconds=lease_seconds)


@unittest.skipUnless(database_available(), "потрібна запущена локальна база (make up)")
class EnqueueTest(unittest.TestCase):
    def test_reserves_one_stable_uuid_per_action(self):
        mid, pid = new_meeting()
        first = enqueue(mid, pid, "missing-documents")
        self.assertEqual(str(uuid.UUID(first)), first)
        self.assertEqual(enqueue(mid, pid, "missing-documents"), first)
        other = enqueue(mid, pid, "reconcile-balances", owner_id="ihor")
        self.assertNotEqual(other, first)
        row = delivery(mid)
        self.assertEqual((row["status"], row["team_id"], row["assignee_id"], row["attempts"]),
                         ("queued", TEAM, ASSIGNEE, 0))

    def test_approval_and_enqueue_happen_together(self):
        mid, pid = new_meeting()
        enqueue(mid, pid, "reconcile-balances", owner_id="ihor")
        action = sql("""SELECT status || '|' || owner_id FROM meeting_app.actions
                        WHERE meeting_id = :'m' AND action_id = 'reconcile-balances';""", m=mid)
        self.assertEqual(action, "approved|ihor")
        self.assertIsNotNone(delivery(mid, "reconcile-balances"))

    def test_failed_enqueue_leaves_action_unapproved(self):
        mid, pid = new_meeting()
        for bad in ({"owner_id": "nobody"}, {"team": ""}):
            with self.subTest(bad=bad), self.assertRaises(subprocess.CalledProcessError):
                enqueue(mid, pid, "reconcile-balances", **dict({"owner_id": "ihor"}, **bad))
        status = sql("""SELECT status FROM meeting_app.actions
                        WHERE meeting_id = :'m' AND action_id = 'reconcile-balances';""", m=mid)
        self.assertEqual(status, "needs_review")
        self.assertIsNone(delivery(mid, "reconcile-balances"))


@unittest.skipUnless(database_available(), "потрібна запущена локальна база (make up)")
class ClaimTest(unittest.TestCase):
    def test_concurrent_workers_cannot_claim_the_same_delivery(self):
        mid, pid = new_meeting()
        enqueue(mid, pid, "missing-documents")
        results = {}

        def slow_claim():
            # Воркер A бере задачу і тримає транзакцію відкритою дві секунди.
            results["a"] = sql("""BEGIN;
                SELECT meeting_app.claim_linear_delivery('worker-a', 30, :'m');
                SELECT pg_sleep(2);
                COMMIT;""", m=mid)

        holder = threading.Thread(target=slow_claim)
        holder.start()
        time.sleep(1)
        results["b_during"] = sql("SELECT meeting_app.claim_linear_delivery('worker-b', 30, :'m');", m=mid)
        holder.join()
        results["b_after"] = sql("SELECT meeting_app.claim_linear_delivery('worker-b', 30, :'m');", m=mid)

        self.assertIn(delivery(mid)["issue_uuid"], results["a"])
        self.assertEqual(results["b_during"], "")
        self.assertEqual(results["b_after"], "")
        row = delivery(mid)
        self.assertEqual((row["status"], row["claimed_by"]), ("in_flight", "worker-a"))


@unittest.skipUnless(database_available(), "потрібна запущена локальна база (make up)")
class DeliveryRecoveryTest(unittest.TestCase):
    def test_successful_create_stores_issue_url(self):
        mid, pid = new_meeting()
        reserved = enqueue(mid, pid, "missing-documents")
        linear = FakeLinear(create=["ok"])
        result = run(linear, mid)
        self.assertEqual(result["status"], "delivered")
        sent = linear.create_calls[0]
        self.assertEqual((sent["id"], sent["teamId"], sent["assigneeId"], sent["dueDate"]),
                         (reserved, TEAM, ASSIGNEE, "2026-11-27"))
        self.assertIn("Я надішлю перелік відсутніх актів", sent["description"])
        row = delivery(mid)
        self.assertEqual((row["status"], row["issue_url"], row["attempts"]),
                         ("delivered", "https://linear.app/test/issue/TST-1", 1))
        self.assertEqual(attempts(mid), ["created"])
        self.assertIsNone(run(linear, mid), "доставлене не береться вдруге")

    def test_crash_after_create_is_recovered_by_reserved_uuid(self):
        mid, pid = new_meeting()
        reserved = enqueue(mid, pid, "missing-documents")
        linear = FakeLinear(create=["crash"])
        with self.assertRaises(WorkerCrash):
            run(linear, mid, worker="worker-a", lease_seconds=1)
        self.assertEqual(delivery(mid)["status"], "in_flight")
        self.assertIsNone(run(linear, mid, worker="worker-b"), "оренда воркера A ще діє")
        time.sleep(1.5)
        result = run(linear, mid, worker="worker-b")
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(len(linear.create_calls), 1, "другого issueCreate не було")
        self.assertEqual(linear.find_calls, [reserved])
        self.assertEqual(delivery(mid)["issue_url"], "https://linear.app/test/issue/TST-1")
        self.assertEqual(attempts(mid), ["found"])

    def test_lost_response_is_checked_before_any_retry(self):
        mid, pid = new_meeting()
        reserved = enqueue(mid, pid, "missing-documents")
        linear = FakeLinear(create=["lost"])
        self.assertEqual(run(linear, mid)["status"], "uncertain")
        self.assertEqual(delivery(mid)["status"], "uncertain")
        result = run(linear, mid)
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(len(linear.create_calls), 1)
        self.assertEqual(linear.find_calls, [reserved])
        row = delivery(mid)
        self.assertEqual((row["issue_url"], row["attempts"]),
                         ("https://linear.app/test/issue/TST-1", 1))
        self.assertEqual(attempts(mid), ["timeout", "found"])

    def test_confirmed_absence_retries_with_the_same_uuid(self):
        mid, pid = new_meeting()
        reserved = enqueue(mid, pid, "missing-documents")
        linear = FakeLinear(create=["timeout", "ok"])
        self.assertEqual(run(linear, mid)["status"], "uncertain")
        self.assertEqual(run(linear, mid)["status"], "delivered")
        self.assertEqual([c["id"] for c in linear.create_calls], [reserved, reserved])
        self.assertEqual(delivery(mid)["attempts"], 2)
        self.assertEqual(attempts(mid), ["timeout", "absent", "created"])

    def test_inaccessible_lookup_never_creates(self):
        mid, pid = new_meeting()
        enqueue(mid, pid, "missing-documents")
        linear = FakeLinear(create=["timeout"], find=["unavailable", "unavailable"])
        run(linear, mid)
        for _ in range(2):
            self.assertEqual(run(linear, mid)["status"], "uncertain")
        self.assertEqual(len(linear.create_calls), 1, "без підтвердження відсутності не створюємо")
        self.assertEqual(attempts(mid), ["timeout", "inaccessible", "inaccessible"])
        self.assertEqual(run(linear, mid)["status"], "delivered")
        self.assertEqual(attempts(mid), ["timeout", "inaccessible", "inaccessible", "absent", "created"])

    def test_exhausted_retries_end_as_failed(self):
        mid, pid = new_meeting()
        enqueue(mid, pid, "missing-documents", max_attempts=2)
        linear = FakeLinear(create=["timeout", "timeout"])
        run(linear, mid)
        run(linear, mid)
        result = run(linear, mid)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(linear.create_calls), 2, "межа спроб не перевищена")
        row = delivery(mid)
        self.assertEqual((row["status"], row["attempts"]), ("failed", 2))
        self.assertEqual(attempts(mid), ["timeout", "absent", "timeout", "absent"])
        self.assertIsNone(run(linear, mid))

    def test_rejection_fails_without_retry(self):
        mid, pid = new_meeting()
        enqueue(mid, pid, "missing-documents")
        linear = FakeLinear(create=["rejected"])
        self.assertEqual(run(linear, mid)["status"], "failed")
        row = delivery(mid)
        self.assertEqual(row["status"], "failed")
        self.assertIn("not a member", row["last_error"])
        self.assertIsNone(run(linear, mid))
        self.assertEqual(len(linear.create_calls), 1)

    def test_rejection_of_an_existing_uuid_keeps_the_issue(self):
        mid, pid = new_meeting()
        reserved = enqueue(mid, pid, "missing-documents")
        linear = FakeLinear(create=["duplicate"])
        self.assertEqual(run(linear, mid)["status"], "delivered")
        self.assertEqual(linear.find_calls, [reserved])
        self.assertEqual(delivery(mid)["issue_url"], "https://linear.app/test/issue/TST-9")
        self.assertEqual(attempts(mid), ["found"])

    def test_queue_tables_change_only_through_functions(self):
        mid, pid = new_meeting()
        enqueue(mid, pid, "missing-documents")
        for statement in (
                "INSERT INTO meeting_app.linear_deliveries (meeting_id, part_id, action_id, team_id, assignee_id)"
                " VALUES (:'m', 'demo-vtt-01', 'reconcile-balances', 't', 'a');",
                "UPDATE meeting_app.linear_deliveries SET status = 'delivered' WHERE meeting_id = :'m';",
                "SELECT meeting_app.held_linear_delivery(gen_random_uuid(), 'w');"):
            with self.subTest(statement), self.assertRaises(subprocess.CalledProcessError):
                sql(statement, m=mid)
        self.assertEqual(delivery(mid)["status"], "queued")


def canned(status, body=None, error=None):
    """Транспорт, що повертає заготовлену HTTP-відповідь або кидає мережеву помилку."""
    sent = []

    def transport(payload):
        sent.append(json.loads(payload))
        if error:
            raise error
        return status, json.dumps(body).encode()

    transport.sent = sent
    return transport


NOT_FOUND = {"data": None, "errors": [{
    "message": "Entity not found: Issue",
    "extensions": {"type": "invalid input", "userPresentableMessage": "Could not find referenced Issue."}}]}
INVALID = {"data": None, "errors": [{
    "message": "Argument Validation Error",
    "extensions": {"type": "invalid input", "userPresentableMessage": "assigneeId must be a UUID"}}]}
ISSUE = {"id": "u-1", "identifier": "FLY-7", "url": "https://linear.app/x/issue/FLY-7"}


class LinearClientTest(unittest.TestCase):
    """Розбір відповідей справжнього Linear API без мережі."""

    def client(self, transport):
        return linear_worker.LinearClient("lin_api_test", transport=transport)

    def test_find_returns_existing_issue(self):
        transport = canned(200, {"data": {"issue": ISSUE}})
        self.assertEqual(self.client(transport).find_issue("u-1"),
                         {"identifier": "FLY-7", "url": "https://linear.app/x/issue/FLY-7"})
        self.assertEqual(transport.sent[0]["variables"], {"id": "u-1"})

    def test_find_reports_confirmed_absence(self):
        self.assertIsNone(self.client(canned(200, NOT_FOUND)).find_issue("u-1"))

    def test_find_without_an_answer_is_inaccessible(self):
        cases = {"no access": canned(401, {"errors": [{"message": "Authentication required"}]}),
                 "server error": canned(503, {}),
                 "rate limited": canned(429, {}),
                 "network": canned(None, error=TimeoutError("timed out")),
                 "other graphql error": canned(200, {"data": None, "errors": [{"message": "Internal"}]})}
        for name, transport in cases.items():
            with self.subTest(name), self.assertRaises(LinearUnavailable):
                self.client(transport).find_issue("u-1")

    def test_create_sends_reserved_uuid_and_returns_issue(self):
        transport = canned(200, {"data": {"issueCreate": {"success": True, "issue": ISSUE}}})
        issue = {"id": "u-1", "teamId": TEAM, "title": "T"}
        self.assertEqual(self.client(transport).create_issue(issue)["identifier"], "FLY-7")
        self.assertEqual(transport.sent[0]["variables"], {"input": issue})

    def test_create_with_unknown_outcome_is_a_timeout(self):
        cases = {"network": canned(None, error=TimeoutError("timed out")),
                 "server error": canned(502, {}),
                 "rate limited": canned(429, {}),
                 "not successful": canned(200, {"data": {"issueCreate": {"success": False, "issue": None}}})}
        for name, transport in cases.items():
            with self.subTest(name), self.assertRaises(LinearTimeout):
                self.client(transport).create_issue({"id": "u-1"})

    def test_create_validation_error_is_a_rejection(self):
        for name, transport in {"invalid input": canned(200, INVALID),
                                "bad request": canned(400, INVALID),
                                "no access": canned(401, {"errors": [{"message": "Authentication required"}]})}.items():
            with self.subTest(name), self.assertRaises(LinearRejected) as caught:
                self.client(transport).create_issue({"id": "u-1"})
        self.assertIn("Authentication required", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
