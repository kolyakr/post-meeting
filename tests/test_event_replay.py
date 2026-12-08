"""Check transcript event replay against independent PostgreSQL connections."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import threading
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from replay import query
from test_telemetry import admin, sql


TEAM = 'synthetic-team'
CHANNEL = 'synthetic-channel'
USERS = {'olena': 'linear-olena'}


def cue(cue_id, text):
    return {'id': cue_id, 'speaker': 'Олена', 'text': text, 'start_ms': 1000, 'end_ms': 2000}


def candidate(cue, action_id, description, due='2026-11-27', status='approved'):
    return {
        'id': action_id, 'cue_id': cue['id'], 'description': description,
        'quote': cue['text'], 'start_ms': cue['start_ms'], 'evidence_cue_ids': [cue['id']],
        'owner_wording': 'Олена', 'deadline_wording': None, 'owner_id': 'olena', 'due_on': due,
        'assignee_id': USERS['olena'], 'status': status,
        'review_reasons': ['deadline_needs_review'] if status == 'needs_review' else [],
    }


class EventReplayWorkflowTests(unittest.TestCase):
    def test_replay_returns_saved_result_and_in_flight_event_waits(self):
        workflow = json.loads((ROOT / 'n8n/workflows/meeting-pipeline.json').read_text(encoding='utf-8'))
        nodes = {node['name']: node for node in workflow['nodes']}
        links = workflow['connections']
        self.assertIn('meeting_app.claim_transcript_event', nodes['Store transcript']['parameters']['query'])
        self.assertEqual(links['Result ready?']['main'][0][0]['node'], 'Return saved result')
        self.assertNotIn('Return saved result', links)
        self.assertEqual(links['Claim acquired?']['main'][1][0]['node'], 'Wait for processing')
        self.assertEqual(links['Wait for processing']['main'][0][0]['node'], 'Store transcript')
        self.assertEqual(links['Resolution saved?']['main'][0][0]['node'], 'Prepare delivery input')
        handoff = json.loads((ROOT / 'n8n/workflows/delivery-handoff.json').read_text(encoding='utf-8'))
        self.assertIn('meeting_app.finish_transcript_event', handoff['nodes'][1]['parameters']['query'])


class EventReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The issue requires a real database. A missing database must fail this check.
        query('SELECT 1;')

    def setUp(self):
        self.mid = 'event-replay-' + uuid.uuid4().hex
        self.initial_cue = cue('1', 'Я надішлю перелік актів до п’ятниці.')
        self.initial = self.payload('first-part', self.initial_cue)
        self.original = candidate(self.initial_cue, 'send-records', 'Надіслати перелік актів')

    def tearDown(self):
        admin("""
            DELETE FROM meeting_app.linear_deliveries WHERE meeting_id=:'m';
            DELETE FROM meeting_app.slack_recaps WHERE meeting_id=:'m';
            DELETE FROM meeting_app.integration_meetings WHERE meeting_id=:'m';
            DELETE FROM meeting_app.processing_runs WHERE meeting_id=:'m';
            DELETE FROM meeting_app.resolution_outputs WHERE meeting_id=:'m';
            DELETE FROM meeting_app.actions WHERE meeting_id=:'m';
            DELETE FROM meeting_app.cues WHERE meeting_id=:'m';
            DELETE FROM meeting_app.transcript_parts WHERE meeting_id=:'m';
            DELETE FROM meeting_app.meetings WHERE meeting_id=:'m';
            """, m=self.mid)

    def payload(self, part_id, *cues):
        return {'version': 1, 'meeting_id': self.mid, 'part_id': part_id,
                'started_at': '2026-11-23T10:00:00+02:00', 'timezone': 'Europe/Kyiv',
                'roster': {'olena': 'Олена'}, 'cues': list(cues)}

    def claim(self, payload):
        return json.loads(sql("SELECT meeting_app.claim_transcript_event(:'p'::jsonb);",
                              p=json.dumps(payload, ensure_ascii=False)))

    def resolve(self, payload, token, candidates):
        return json.loads(sql("""
            SELECT meeting_app.store_event_resolution(:'m', :'p', :'t'::uuid, :'a'::jsonb, '[]'::jsonb);
            """, m=self.mid, p=payload['part_id'], t=token, a=json.dumps(candidates, ensure_ascii=False)))

    def finish(self, payload, token):
        return json.loads(sql("""
            SELECT meeting_app.finish_transcript_event(:'m', :'p', :'t'::uuid, :'team', :'channel', :'u'::jsonb);
            """, m=self.mid, p=payload['part_id'], t=token, team=TEAM, channel=CHANNEL, u=json.dumps(USERS)))

    def stored(self, table):
        return sql(f"SELECT count(*) FROM meeting_app.{table} WHERE meeting_id=:'m';", m=self.mid)

    def test_concurrent_event_reuses_persisted_result_and_ids(self):
        start = threading.Barrier(2)
        both_claimed = threading.Barrier(2)
        completed = threading.Event()

        def worker():
            start.wait(timeout=15)
            claim = self.claim(self.initial)
            both_claimed.wait(timeout=15)
            if claim['status'] == 'claimed':
                try:
                    self.resolve(self.initial, claim['token'], [self.original])
                    return claim['status'], self.finish(self.initial, claim['token'])
                finally:
                    completed.set()
            self.assertEqual(claim['status'], 'processing')
            self.assertTrue(completed.wait(timeout=15))
            replay = self.claim(self.initial)
            self.assertEqual(replay['status'], 'completed')
            return claim['status'], replay['result']

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = (pool.submit(worker) for _ in range(2))
            a, b = first.result(timeout=45), second.result(timeout=45)
        self.assertCountEqual([a[0], b[0]], ['claimed', 'processing'])
        self.assertEqual(a[1], b[1])
        self.assertEqual(self.stored('transcript_parts'), '1')
        self.assertEqual(self.stored('processing_runs'), '1')
        self.assertEqual(admin("SELECT count(*) FROM meeting_app.resolution_outputs WHERE meeting_id=:'m';",
                               m=self.mid), '1')
        self.assertEqual(a[1], json.loads(admin("""
            SELECT result FROM meeting_app.transcript_events WHERE meeting_id=:'m' AND part_id=:'p';
            """, m=self.mid, p=self.initial['part_id'])))
        expected = [{'part_id': 'first-part', 'action_id': 'send-records'}]
        self.assertEqual(a[1]['actions'], expected)
        self.assertEqual(json.loads(sql("""
            SELECT jsonb_agg(jsonb_build_object('part_id', part_id, 'action_id', action_id))
            FROM meeting_app.actions WHERE meeting_id=:'m';""", m=self.mid)), expected)
        self.assertEqual(a[1]['run_id'], sql(
            "SELECT run_id FROM meeting_app.processing_runs WHERE meeting_id=:'m';", m=self.mid))
        self.assertEqual(self.stored('linear_deliveries'), '1')

        changed = self.payload('first-part', cue('1', 'Інша версія того самого транскрипту.'))
        with self.assertRaises(subprocess.CalledProcessError):
            self.claim(changed)

    def test_late_part_preserves_its_cues_and_does_not_requeue_repeated_commitment(self):
        initial = self.claim(self.initial)
        self.resolve(self.initial, initial['token'], [self.original])
        self.finish(self.initial, initial['token'])
        reserved = sql("SELECT issue_uuid FROM meeting_app.linear_deliveries WHERE meeting_id=:'m';", m=self.mid)

        repeated = cue('1', 'Підтверджую, що надішлю перелік актів до п’ятниці.')
        new = cue('2', 'Я також підготую звірку рахунків, а дату ми ще погодимо.')
        late = self.payload('late-part', repeated, new)
        late_actions = [
            candidate(repeated, 'repeated', ' надіслати  перелік актів '),
            candidate(new, 'prepare-reconciliation', 'Підготувати звірку рахунків', due=None, status='needs_review'),
        ]
        claim = self.claim(late)
        self.resolve(late, claim['token'], late_actions)
        result = self.finish(late, claim['token'])

        self.assertEqual(self.stored('transcript_parts'), '2')
        self.assertEqual(self.stored('processing_runs'), '2')
        self.assertEqual(self.stored('actions'), '2')
        self.assertCountEqual(result['actions'], [
            {'part_id': 'first-part', 'action_id': 'send-records'},
            {'part_id': 'late-part', 'action_id': 'prepare-reconciliation'},
        ])
        self.assertEqual(result['delivery']['pending_reviews'], 1)
        self.assertEqual(self.stored('linear_deliveries'), '1')
        self.assertEqual(sql("SELECT issue_uuid FROM meeting_app.linear_deliveries WHERE meeting_id=:'m';",
                             m=self.mid), reserved)
        self.assertEqual(json.loads(sql("""
            SELECT jsonb_object_agg(part_id, original_text) FROM meeting_app.cues
            WHERE meeting_id=:'m' AND cue_id='1';
            """, m=self.mid)), {'first-part': self.initial_cue['text'], 'late-part': repeated['text']})
        self.assertEqual(self.claim(late)['result'], result)

    def test_changed_deadline_is_not_suppressed(self):
        initial = self.claim(self.initial)
        self.resolve(self.initial, initial['token'], [self.original])
        self.finish(self.initial, initial['token'])
        changed = cue('1', 'Я надішлю перелік актів до 30 листопада.')
        late = self.payload('late-part', changed)
        claim = self.claim(late)
        self.resolve(late, claim['token'], [
            candidate(changed, 'changed-deadline', self.original['description'], due='2026-11-30',
                      status='needs_review'),
        ])
        result = self.finish(late, claim['token'])
        self.assertEqual(result['actions'], [{'part_id': 'late-part', 'action_id': 'changed-deadline'}])
        self.assertEqual(result['delivery']['pending_reviews'], 1)

    def test_expired_claim_can_resume_saved_resolution_and_fences_old_worker(self):
        first = self.claim(self.initial)
        self.resolve(self.initial, first['token'], [self.original])
        admin("""
            UPDATE meeting_app.transcript_events SET lease_until=clock_timestamp()
            WHERE meeting_id=:'m' AND part_id=:'p';
            """, m=self.mid, p=self.initial['part_id'])

        next_claim = self.claim(self.initial)
        self.assertEqual(next_claim['status'], 'claimed')
        self.assertTrue(next_claim['resolved'])
        self.assertNotEqual(first['token'], next_claim['token'])
        with self.assertRaises(subprocess.CalledProcessError):
            self.finish(self.initial, first['token'])
        result = self.finish(self.initial, next_claim['token'])
        self.assertEqual(self.finish(self.initial, next_claim['token']), result)
        self.assertEqual(result['actions'], [{'part_id': 'first-part', 'action_id': 'send-records'}])
        self.assertEqual(self.stored('processing_runs'), '1')
        self.assertEqual(self.stored('linear_deliveries'), '1')

    def test_replaying_a_pre_migration_result_reuses_its_run(self):
        sql("SELECT meeting_app.store_transcript(:'p'::jsonb);",
            p=json.dumps(self.initial, ensure_ascii=False))
        sql("SELECT meeting_app.store_resolution(:'m', :'p', :'a'::jsonb, '[]'::jsonb);",
            m=self.mid, p=self.initial['part_id'], a=json.dumps([self.original], ensure_ascii=False))
        run_id = sql("""
            INSERT INTO meeting_app.processing_runs(meeting_id, part_id, started_at, completed_at)
            VALUES (:'m', :'p', now(), now()) RETURNING run_id;
            """, m=self.mid, p=self.initial['part_id'])

        claim = self.claim(self.initial)
        self.assertTrue(claim['resolved'])
        result = self.finish(self.initial, claim['token'])
        self.assertEqual(result['run_id'], run_id)
        self.assertEqual(result['actions'], [{'part_id': 'first-part', 'action_id': 'send-records'}])
        self.assertEqual(self.stored('processing_runs'), '1')


if __name__ == '__main__':
    unittest.main()
