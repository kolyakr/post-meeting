"""Compare persisted and provider identities across a split recovery run.

Expected controlled run: concurrent copies share one processing result. Groq
recovers from 429. A lost Linear create response is found by reserved UUID.
Slack recovers a lost first post and later edits that same message after a late
part and chair approval. A repeated commitment and stale approval add no work.
Only the opt-in sandbox case writes to real providers and reads their IDs back.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import delivery_cycle
import linear_worker
import slack_worker
from configure_integration import validate
from resolution import resolve_actions
from test_linear_recovery import FakeLinear
from test_provider_retry import controlled_responses, transcript
from test_slack_recovery import FakeSlack
from test_telemetry import admin, sql

SYNTHETIC_CONFIG = {
    'team_id': 'recovery-test-team',
    'channel_id': 'recovery-test-channel',
    'assignable_users': {'olena': 'linear-test-olena', 'ihor': 'linear-test-ihor'},
}
SANDBOX_CONFIG = os.environ.get('POST_MEETING_RECOVERY_SANDBOX_CONFIG')


def evidence(label, **details):
    print('\n' + label + ' ' + json.dumps(details, sort_keys=True, ensure_ascii=True), flush=True)


class RecoveryDatabase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The recovery assertions require actual persisted state in PostgreSQL.
        sql('SELECT 1;')

    def setUp(self):
        self.meeting = transcript()
        self.mid = 'recovery-test-' + uuid.uuid4().hex
        self.meeting['meeting_id'] = self.mid
        self.pid = self.meeting['part_id']
        self.chair = self.mid + '-chair'
        self.addCleanup(self.cleanup_meeting)

    def cleanup_meeting(self):
        admin("""
            BEGIN;
            DELETE FROM meeting_app.linear_delivery_attempts
              WHERE issue_uuid IN (SELECT issue_uuid FROM meeting_app.linear_deliveries WHERE meeting_id=:'m');
            DELETE FROM meeting_app.slack_recap_attempts WHERE meeting_id=:'m';
            DELETE FROM meeting_app.linear_deliveries WHERE meeting_id=:'m';
            DELETE FROM meeting_app.slack_recaps WHERE meeting_id=:'m';
            DELETE FROM meeting_app.review_audit WHERE meeting_id=:'m';
            DELETE FROM meeting_app.review_submissions WHERE payload->>'meeting_id'=:'m';
            DELETE FROM meeting_app.review_versions WHERE meeting_id=:'m';
            DELETE FROM meeting_app.review_chairs WHERE user_id=:'chair';
            DELETE FROM meeting_app.processing_runs WHERE meeting_id=:'m';
            DELETE FROM meeting_app.resolution_outputs WHERE meeting_id=:'m';
            DELETE FROM meeting_app.decisions WHERE meeting_id=:'m';
            DELETE FROM meeting_app.actions WHERE meeting_id=:'m';
            DELETE FROM meeting_app.cues WHERE meeting_id=:'m';
            DELETE FROM meeting_app.transcript_parts WHERE meeting_id=:'m';
            DELETE FROM meeting_app.meetings WHERE meeting_id=:'m';
            COMMIT;
            """, m=self.mid, chair=self.chair)

    def claim(self, part):
        return json.loads(sql("SELECT meeting_app.claim_transcript_event(:'p'::jsonb);",
                              p=json.dumps(part, ensure_ascii=False)))

    def process(self, part, claim, responses, config):
        self.assertEqual(claim['status'], 'claimed')
        controlled = controlled_responses(responses, part)
        outcome = controlled['outcome']
        self.assertEqual(outcome['status'], 'succeeded')
        saved = json.loads(sql("SELECT meeting_app.record_extraction_outcome(:'m', :'p', :'o'::jsonb);",
                               m=self.mid, p=part['part_id'], o=json.dumps(outcome, ensure_ascii=False)))
        result = saved['result']
        actions = resolve_actions(part, result['actions'], config['assignable_users'])
        sql("SELECT meeting_app.store_event_resolution(:'m', :'p', :'t'::uuid, :'a'::jsonb, :'d'::jsonb);",
            m=self.mid, p=part['part_id'], t=claim['token'], a=json.dumps(actions, ensure_ascii=False),
            d=json.dumps(result['decisions'], ensure_ascii=False))
        completed = json.loads(sql("""
            SELECT meeting_app.finish_transcript_event(:'m', :'p', :'t'::uuid, :'team', :'channel', :'u'::jsonb);
            """, m=self.mid, p=part['part_id'], t=claim['token'], team=config['team_id'],
            channel=config['channel_id'], u=json.dumps(config['assignable_users'])))
        return completed, controlled['waits']

    def cycle(self, linear, slack, config=SYNTHETIC_CONFIG):
        return delivery_cycle.run_cycle(self.mid, config, linear, slack, 'recovery-test-worker')

    def snapshot(self):
        return json.loads(sql("""
            SELECT jsonb_build_object(
                'parts', ARRAY(SELECT part_id FROM meeting_app.transcript_parts
                               WHERE meeting_id=:'m' ORDER BY part_id),
                'runs', ARRAY(SELECT jsonb_build_object('part_id', part_id, 'run_id', run_id)
                              FROM meeting_app.processing_runs WHERE meeting_id=:'m' ORDER BY part_id, run_id),
                'actions', ARRAY(SELECT jsonb_build_object('part_id', part_id, 'action_id', action_id, 'status', status)
                                 FROM meeting_app.actions WHERE meeting_id=:'m' ORDER BY part_id, action_id),
                'linear', ARRAY(SELECT jsonb_build_object('part_id', part_id, 'action_id', action_id,
                                                         'uuid', issue_uuid, 'identifier', issue_identifier,
                                                         'url', issue_url, 'status', status)
                                FROM meeting_app.linear_deliveries WHERE meeting_id=:'m' ORDER BY part_id, action_id),
                'slack', (SELECT jsonb_build_object('channel', channel, 'ts', ts, 'status', status,
                                                    'revision', revision, 'posted_revision', posted_revision,
                                                    'links', content->'links', 'pending_reviews', content->'pending_reviews')
                          FROM meeting_app.slack_recaps WHERE meeting_id=:'m')
            );
            """, m=self.mid))


class EndToEndRecoveryTests(RecoveryDatabase):
    def approve(self, part_id, submission, database=sql):
        return json.loads(database("""
            SELECT meeting_app.submit_review(:'m', :'p', 'reconcile-amounts', :'chair', :'s'::uuid, 0,
                                             'approve', 'Звірити суми за актами', 'ihor', NULL);
            """, m=self.mid, p=part_id, chair=self.chair, s=submission))

    def test_concurrent_replay_partial_failures_and_slack_only_recovery(self):
        start = threading.Barrier(2)

        def concurrent_claim(_worker):
            start.wait(timeout=20)
            return self.claim(self.meeting)

        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(concurrent_claim, range(2)))
        self.assertCountEqual([claim['status'] for claim in claims], ['claimed', 'processing'])
        original, waits = self.process(self.meeting, next(c for c in claims if c['status'] == 'claimed'),
                                       ['rate_limit', 'valid'], SYNTHETIC_CONFIG)
        self.assertEqual(waits, [2])
        self.assertEqual(admin("""
            SELECT status || '|' || attempts FROM meeting_app.extraction_outcomes
            WHERE meeting_id=:'m' AND part_id=:'p';
            """, m=self.mid, p=self.pid), 'succeeded|2')
        queued = self.snapshot()
        self.assertEqual(queued['parts'], [self.pid])
        self.assertEqual(queued['runs'], [{'part_id': self.pid, 'run_id': original['run_id']}])
        self.assertEqual(original['actions'], [{'part_id': self.pid, 'action_id': 'send-acts'}])
        self.assertEqual(len(queued['linear']), 1)
        first_uuid = queued['linear'][0]['uuid']
        self.assertEqual(self.claim(self.meeting), {'status': 'completed', 'result': original})
        self.assertEqual(self.snapshot(), queued)

        linear = FakeLinear(create=['lost'])
        slack = FakeSlack(post=['lost'], find=['unavailable'], update=['timeout'])
        uncertain = self.cycle(linear, slack)
        self.assertEqual(uncertain['linear'][0]['status'], 'uncertain')
        self.assertIsNone(uncertain['slack'])
        linear_lost = self.snapshot()
        self.assertEqual(linear_lost['linear'][0]['uuid'], first_uuid)
        self.assertIsNone(linear_lost['linear'][0]['url'])
        self.assertEqual(list(linear.issues), [first_uuid])
        description = linear.create_calls[0]['description']
        self.assertIn('**Source · 04:12**', description)
        self.assertEqual(description.count(self.meeting['cues'][0]['text']), 1)

        confirmed = self.cycle(linear, slack)
        self.assertEqual(linear.find_calls, [first_uuid])
        self.assertEqual(len(linear.create_calls), 1)
        self.assertEqual(confirmed['slack']['status'], 'uncertain')
        slack_lost = self.snapshot()
        self.assertIsNone(slack_lost['slack']['ts'])
        self.assertEqual(slack_lost['linear'][0]['url'], linear.issues[first_uuid]['url'])
        self.assertEqual(len(slack.messages), 1)
        ts = next(iter(slack.messages))

        for state in ('uncertain', 'posted'):
            slack_recovery = self.cycle(linear, slack)
            self.assertEqual(slack_recovery['linear'], [])
            self.assertEqual(slack_recovery['slack']['status'], state)
            self.assertEqual(self.snapshot()['linear'], slack_lost['linear'])
        self.assertEqual(len(slack.posts), 1)
        self.assertEqual(self.snapshot()['slack']['ts'], ts)

        late_cue = dict(self.meeting['cues'][0], text='Я ще раз підтверджую, що надішлю перелік актів.')
        new_cue = {'id': '2', 'speaker': 'Ігор', 'start_ms': 300000, 'end_ms': 303000,
                   'text': 'Хтось має звірити суми за актами.'}
        late = dict(self.meeting, part_id='late-transcript', cues=[late_cue, new_cue])
        late_result, _ = self.process(late, self.claim(late), ['late_valid'], SYNTHETIC_CONFIG)
        late_pending = self.snapshot()
        self.assertEqual(late_pending['parts'], [self.pid, late['part_id']])
        self.assertCountEqual(late_result['actions'], [
            {'part_id': self.pid, 'action_id': 'send-acts'},
            {'part_id': late['part_id'], 'action_id': 'reconcile-amounts'},
        ])
        self.assertCountEqual(late_pending['actions'], [
            {'part_id': self.pid, 'action_id': 'send-acts', 'status': 'approved'},
            {'part_id': late['part_id'], 'action_id': 'reconcile-amounts', 'status': 'needs_review'},
        ])
        self.assertEqual(late_pending['linear'], slack_lost['linear'])
        self.assertEqual(late_pending['slack']['pending_reviews'], 1)
        self.assertEqual(sql("""
            SELECT count(*) FROM meeting_app.cues WHERE meeting_id=:'m' AND cue_id='1';
            """, m=self.mid), '2')

        admin("INSERT INTO meeting_app.review_chairs(user_id) VALUES (:'chair');", chair=self.chair)
        submission = str(uuid.uuid4())
        decision = self.approve(late['part_id'], submission)
        self.assertEqual((decision['status'], decision['version']), ('approved', 1))
        self.assertEqual(self.approve(late['part_id'], submission), decision)
        with self.assertRaises(subprocess.CalledProcessError) as stale:
            self.approve(late['part_id'], str(uuid.uuid4()),
                         database=lambda query, **values: admin('SET ROLE meeting_writer; ' + query, **values))
        self.assertIn('Stale review submission', stale.exception.stderr)
        self.assertEqual(admin("SELECT count(*) FROM meeting_app.review_audit WHERE meeting_id=:'m';",
                               m=self.mid), '1')

        partial = self.cycle(linear, slack)
        self.assertEqual(partial['slack']['status'], 'uncertain')
        before_slack_retry = self.snapshot()
        self.assertEqual(before_slack_retry['slack']['ts'], ts)
        self.assertEqual(len(before_slack_retry['linear']), 2)
        self.assertEqual(before_slack_retry['linear'][0], slack_lost['linear'][0])
        self.assertEqual(len(linear.create_calls), 2)
        self.assertEqual(set(linear.issues), {issue['uuid'] for issue in before_slack_retry['linear']})
        calls_before = (list(linear.create_calls), list(linear.find_calls))

        recovered = self.cycle(linear, slack)
        self.assertEqual(recovered['linear'], [])
        self.assertEqual(recovered['slack']['status'], 'posted')
        final = self.snapshot()
        self.assertEqual(final['linear'], before_slack_retry['linear'])
        self.assertEqual(final['slack']['links'], before_slack_retry['slack']['links'])
        self.assertEqual(final['slack']['ts'], ts)
        self.assertEqual(final['slack']['revision'], final['slack']['posted_revision'])
        self.assertEqual(final['slack']['pending_reviews'], 0)
        self.assertEqual(len(slack.messages), 1)
        self.assertEqual(len(slack.posts), 1)
        self.assertEqual(len(slack.updates), 2)
        self.assertEqual((linear.create_calls, linear.find_calls), calls_before)
        for issue in final['linear']:
            self.assertEqual(issue['status'], 'delivered')
            self.assertEqual(linear.issues[issue['uuid']]['url'], issue['url'])
            self.assertIn(issue['url'], slack.text(ts))
        self.assertIn('Чекає на тімліда: 0', slack.text(ts))
        self.assertEqual(final['runs'], late_pending['runs'])
        self.assertEqual(self.claim(self.meeting)['result'], original)
        self.assertEqual(self.claim(late)['result'], late_result)
        self.assertEqual(self.snapshot(), final)

        evidence('RECOVERY_EVIDENCE', meeting_id=self.mid,
                 simulated=['Groq 429', 'lost Linear response', 'lost Slack response',
                            'unavailable Slack history', 'Slack update timeout'],
                 sandbox_writes=[], database='PostgreSQL',
                 checkpoints={'queued': queued, 'linear_response_lost': linear_lost,
                              'slack_response_lost': slack_lost, 'late_part': late_pending,
                              'before_slack_only_retry': before_slack_retry, 'recovered': final})


@unittest.skipUnless(SANDBOX_CONFIG, 'requires an explicitly selected Linear and Slack sandbox configuration')
class SandboxReadbackTests(RecoveryDatabase):
    def test_synthetic_delivery_is_read_back_from_both_sandboxes(self):
        config = validate(json.loads(Path(SANDBOX_CONFIG).read_text(encoding='utf-8')))
        key, token = linear_worker._api_key(), slack_worker._token()
        self.assertTrue(key.startswith('lin_api_') and token.startswith('xoxb-'),
                        'Set sandbox credentials in the local environment')
        self.assertIn('olena', config['assignable_users'])
        linear, slack = linear_worker.LinearClient(key), slack_worker.SlackClient(token)
        self.process(self.meeting, self.claim(self.meeting), ['valid'], config)
        before = self.snapshot()
        self.assertEqual(len(before['linear']), 1)
        reserved = before['linear'][0]['uuid']
        self.assertIsNone(linear.find_issue(reserved))
        self.assertIsNone(slack.find_recap(config['channel_id'], self.mid))
        self.cycle(linear, slack, config)
        after = self.snapshot()
        self.assertEqual(len(after['linear']), 1)
        issue = after['linear'][0]
        recap = after['slack']
        self.assertEqual((issue['uuid'], issue['status']), (reserved, 'delivered'))
        self.assertEqual(linear.find_issue(reserved), {'identifier': issue['identifier'], 'url': issue['url']})
        self.assertEqual(recap['status'], 'posted')
        self.assertEqual(slack.find_recap(config['channel_id'], self.mid), recap['ts'])
        self.assertEqual([link['url'] for link in recap['links']], [issue['url']])
        replay = self.cycle(linear, slack, config)
        self.assertEqual(replay['linear'], [])
        self.assertIsNone(replay['slack'])
        self.assertEqual(self.snapshot(), after)
        evidence('SANDBOX_EVIDENCE', meeting_id=self.mid, simulated=['Groq extraction'],
                 sandbox_writes={'linear': {'uuid': reserved, 'identifier': issue['identifier'], 'url': issue['url']},
                                 'slack': {'channel': recap['channel'], 'ts': recap['ts']}},
                 database='PostgreSQL', checkpoints={'queued': before, 'verified': after})


if __name__ == '__main__':
    unittest.main()
