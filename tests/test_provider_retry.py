"""Exercise extraction retry with fixed responses and real persisted meeting state."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from fixture import reference_payload
from resolution import resolve_actions
from test_telemetry import admin, sql

RESPONSES = json.loads((ROOT / 'fixtures/provider_retry/responses.json').read_text(encoding='utf-8'))
USERS = {'olena': 'synthetic-olena'}


def extraction_workflow():
    return json.loads((ROOT / 'n8n/workflows/extraction.json').read_text(encoding='utf-8'))


def transcript():
    sample = reference_payload()
    return {key: sample[key] for key in ('version', 'meeting_id', 'part_id', 'started_at', 'timezone', 'roster', 'cues')}


def controlled_responses(names, meeting=None, max_attempts=3):
    """Run the exported classifier with a fixed sequence and capture waits without sleeping."""
    workflow = extraction_workflow()
    source = next(node['parameters']['jsCode'] for node in workflow['nodes'] if node['name'] == 'Validate evidence')
    runner = """
const args = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const evaluate = new Function('$input', '$', '$runIndex', args.source);
const previous = () => ({ first: () => ({ json: { meeting: args.meeting, max_attempts: args.max_attempts } }) });
const waits = [];
for (const [i, response] of args.responses.entries()) {
  const input = { first: () => ({ json: response }) };
  const [item] = evaluate(input, previous, i);
  if (item.json.status !== 'retry') {
    process.stdout.write(JSON.stringify({outcome: item.json, waits}));
    process.exit(0);
  }
  waits.push(item.json.wait_seconds);
}
throw new Error('Fixture ended before terminal outcome');
"""
    responses = [dict(RESPONSES[name]) for name in names]
    for response in responses:
        if isinstance(response['body'], dict):
            response['body'] = json.dumps(response['body'], ensure_ascii=False)
    encoded = json.dumps({'source': source, 'responses': responses,
                          'max_attempts': max_attempts, 'meeting': meeting or transcript()})
    result = subprocess.run(['node', '-e', runner], input=encoded, text=True, encoding='utf-8',
                            capture_output=True)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


class ProviderRetryPolicyTests(unittest.TestCase):
    def test_rate_limit_then_valid_output_with_fixed_wait(self):
        run = controlled_responses(['rate_limit', 'valid'])
        self.assertEqual(run['waits'], [2])
        self.assertEqual(run['outcome']['status'], 'succeeded')
        self.assertEqual(run['outcome']['attempts'], 2)
        self.assertEqual([a['id'] for a in run['outcome']['result']['actions']], ['send-acts'])

    def test_exhaustion_stops_at_the_configured_attempt_bound(self):
        run = controlled_responses(['rate_limit', 'rate_limit', 'valid'], max_attempts=2)
        self.assertEqual(run, {'waits': [2], 'outcome': {
            'status': 'failed', 'attempts': 2, 'error_code': 'rate_limited'}})

    def test_invalid_and_other_failed_output_never_return_candidates(self):
        for fixture, code in (('invalid_json', 'invalid_output'), ('unknown_cue', 'invalid_output'),
                              ('unavailable', 'provider_error')):
            with self.subTest(fixture=fixture):
                run = controlled_responses([fixture, 'valid'])
                self.assertEqual(run, {'waits': [], 'outcome': {
                    'status': 'failed', 'attempts': 1, 'error_code': code}})

    def test_workflow_persists_failure_before_stopping_and_reuses_saved_result(self):
        workflow = extraction_workflow()
        nodes = {node['name']: node for node in workflow['nodes']}
        routes = workflow['connections']

        def destinations(name):
            return [branch[0]['node'] for branch in routes[name]['main']]

        self.assertEqual(destinations('Result cached?'), ['Return validated extraction', 'Groq extraction'])
        self.assertEqual(destinations('Retry rate limit?'), ['Wait before retry', 'Store extraction outcome'])
        self.assertEqual(destinations('Wait before retry'), ['Groq extraction'])
        self.assertEqual(destinations('Store extraction outcome'), ['Extraction succeeded?'])
        self.assertEqual(destinations('Extraction succeeded?'), ['Return validated extraction', 'Stop extraction'])
        self.assertEqual(nodes['Stop extraction']['type'], 'n8n-nodes-base.stopAndError')
        self.assertNotIn('Stop extraction', routes)
        self.assertIn('meeting_app.record_extraction_outcome',
                      nodes['Store extraction outcome']['parameters']['query'])
        self.assertEqual(nodes['Groq extraction']['credentials']['httpHeaderAuth']['id'], 'PostMeetingGroq')
        response = nodes['Groq extraction']['parameters']['options']['response']['response']
        self.assertEqual(response, {'fullResponse': True, 'neverError': True,
                                    'responseFormat': 'text', 'outputPropertyName': 'body'})
        self.assertNotIn('LINEAR_API_KEY', json.dumps(workflow))
        self.assertNotIn('SLACK_BOT_TOKEN', json.dumps(workflow))


class LongTranscriptTests(unittest.TestCase):
    def run_parts(self, meeting, responses, max_attempts=3):
        """Run the exported nodes over the retry loop and capture every provider request."""
        nodes = {node['name']: node['parameters'] for node in extraction_workflow()['nodes']}
        runner = """
const args = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const item = json => ({first: () => ({json})});
const prepare = new Function('$input', '$', args.prepare);
const evaluate = new Function('$input', '$', '$runIndex', args.evaluate);
const prepared = prepare(item({meeting: args.meeting}), () => item({max_attempts: args.max_attempts}))[0].json;
const waits = [], requests = [prepared.request];
const lookup = name => name === 'Prepare extraction' ? item(prepared)
  : {first: (branch, run) => ({json: waits[run]})};
for (const [i, response] of args.responses.entries()) {
  const [{json}] = evaluate(item(response), lookup, i);
  if (json.status !== 'retry') {
    process.stdout.write(JSON.stringify({outcome: json, waits: waits.map(w => w.wait_seconds), requests}));
    process.exit(0);
  }
  waits.push(json);
  requests.push(json.request);
}
throw new Error('Fixture ended before terminal outcome');
"""
        result = subprocess.run(['node', '-e', runner], text=True, encoding='utf-8', capture_output=True,
                                input=json.dumps({'prepare': nodes['Prepare extraction']['jsCode'],
                                                  'evaluate': nodes['Validate evidence']['jsCode'],
                                                  'meeting': meeting, 'responses': responses,
                                                  'max_attempts': max_attempts}))
        if result.returncode:
            raise AssertionError(result.stderr)
        run = json.loads(result.stdout)
        run['sources'] = [json.loads(request['messages'][1]['content']) for request in run['requests']]
        return run

    def long_meeting(self):
        meeting = transcript()
        speaker = meeting['cues'][0]['speaker']
        meeting['cues'] = [{'id': str(i), 'start_ms': i * 1000, 'end_ms': i * 1000 + 900, 'speaker': speaker,
                            'text': f'Я надішлю акт номер {i} завтра. ' + 'Довга розмова. ' * 10} for i in range(1, 66)]
        return meeting

    @staticmethod
    def response(cue_id, action_id='a1', reset='7.2s', **extra):
        action = {'id': action_id, 'description': 'Надіслати акт', 'cue_id': cue_id, 'owner_wording': 'Я',
                  'deadline_wording': 'завтра', **extra}
        content = json.dumps({'actions': [action], 'decisions': [{'cue_id': cue_id, 'text': 'Рішення ' + cue_id}]})
        return {'statusCode': 200, 'headers': {'x-ratelimit-reset-tokens': reset},
                'body': json.dumps({'choices': [{'message': {'content': content}}]})}

    def test_short_transcript_stays_one_unchanged_request(self):
        meeting = transcript()
        run = self.run_parts(meeting, [self.response(meeting['cues'][0]['id'])])
        self.assertEqual(run['waits'], [])
        self.assertEqual(run['sources'][0]['cues'], meeting['cues'])
        self.assertNotIn('reasoning_effort', run['requests'][0])
        self.assertEqual(run['outcome']['attempts'], 1)

    def test_long_transcript_covers_every_cue_once_and_merges_results(self):
        meeting = self.long_meeting()
        limit = [dict(RESPONSES['rate_limit'])]
        run = self.run_parts(meeting, [self.response('1')] + limit + [
            self.response('60', reset='1m2.5s'), self.response('60', 'b1')])
        parts = [run['sources'][0], run['sources'][1], run['sources'][3]]
        self.assertEqual(run['sources'][1], run['sources'][2])  # a refused part is sent again, not skipped
        self.assertEqual([c['id'] for part in parts for c in part['cues']], [c['id'] for c in meeting['cues']])
        self.assertEqual(run['waits'], [8, 2, 60])
        self.assertEqual(run['outcome']['attempts'], 2)
        actions = run['outcome']['result']['actions']
        self.assertEqual([a['id'] for a in actions], ['a1', 'part2-a1', 'b1'])
        self.assertEqual(len(run['outcome']['result']['decisions']), 3)
        self.assertEqual([a['id'] for a in parts[2]['earlier']['actions']], ['a1', 'part2-a1'])

    def test_later_part_can_correct_an_earlier_action(self):
        run = self.run_parts(self.long_meeting(), [self.response('1'), self.response('59', 'b', supersedes='a1'),
                                                   self.response('60', 'c')])
        self.assertEqual(run['outcome']['result']['actions'][1]['supersedes'], 'a1')

    def test_invalid_later_part_never_returns_partial_candidates(self):
        run = self.run_parts(self.long_meeting(), [self.response('1')] + [self.response('999', 'b')] * 2, max_attempts=2)
        self.assertEqual(run['outcome'], {'status': 'failed', 'attempts': 2, 'error_code': 'invalid_output'})

    def test_malformed_later_part_is_requested_again(self):
        malformed = {'statusCode': 400, 'headers': {}, 'body': '{"error":{"code":"json_validate_failed"}}'}
        run = self.run_parts(self.long_meeting(), [self.response('1'), self.response('999', 'b'), malformed,
                                                   self.response('59', 'b'), self.response('60', 'c')])
        self.assertEqual(run['sources'][1], run['sources'][2])
        self.assertEqual(run['sources'][1], run['sources'][3])
        self.assertEqual([a['id'] for a in run['outcome']['result']['actions']], ['a1', 'b', 'c'])


class ProviderRetryDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The state and identity assertions require a real PostgreSQL database.
        sql('SELECT 1;')

    def setUp(self):
        self.meeting = transcript()
        self.meeting['meeting_id'] = 'provider-test-' + uuid.uuid4().hex
        self.mid, self.pid = self.meeting['meeting_id'], self.meeting['part_id']
        sql("SELECT meeting_app.store_transcript(:'payload'::jsonb);",
            payload=json.dumps(self.meeting, ensure_ascii=False))

    def tearDown(self):
        admin("""
            DELETE FROM meeting_app.linear_deliveries WHERE meeting_id=:'m';
            DELETE FROM meeting_app.slack_recaps WHERE meeting_id=:'m';
            DELETE FROM meeting_app.integration_meetings WHERE meeting_id=:'m';
            DELETE FROM meeting_app.resolution_outputs WHERE meeting_id=:'m';
            DELETE FROM meeting_app.actions WHERE meeting_id=:'m';
            DELETE FROM meeting_app.cues WHERE meeting_id=:'m';
            DELETE FROM meeting_app.transcript_parts WHERE meeting_id=:'m';
            DELETE FROM meeting_app.meetings WHERE meeting_id=:'m';
            """, m=self.mid)

    def record(self, outcome):
        return json.loads(sql("SELECT meeting_app.record_extraction_outcome(:'m', :'p', :'o'::jsonb);",
                              m=self.mid, p=self.pid, o=json.dumps(outcome, ensure_ascii=False)))

    def read_saved(self):
        return json.loads(sql("SELECT coalesce(meeting_app.saved_extraction(:'m', :'p'), 'null'::jsonb);",
                              m=self.mid, p=self.pid))

    def test_exhaustion_and_invalid_output_are_visible_and_block_delivery(self):
        for names, limit, reason, attempts in (
            (['rate_limit', 'rate_limit'], 2, 'rate_limited', 2),
            (['unknown_cue'], 3, 'invalid_output', 1),
        ):
            outcome = controlled_responses(names, self.meeting, limit)['outcome']
            self.assertEqual(self.record(outcome), outcome)
            self.assertEqual(admin("""
                SELECT status, attempts, error_code FROM meeting_app.extraction_outcomes
                WHERE meeting_id=:'m' AND part_id=:'p';
                """, m=self.mid, p=self.pid), f'failed|{attempts}|{reason}')
            self.assertIsNone(self.read_saved())
            self.assertEqual(sql("SELECT count(*) FROM meeting_app.actions WHERE meeting_id=:'m';", m=self.mid), '0')
            self.assertEqual(sql("SELECT count(*) FROM meeting_app.linear_deliveries WHERE meeting_id=:'m';",
                                 m=self.mid), '0')

    def test_valid_resume_keeps_original_meeting_and_action_identity(self):
        failed = controlled_responses(['rate_limit'], self.meeting, max_attempts=1)['outcome']
        self.record(failed)
        replay = sql("SELECT meeting_app.store_transcript(:'payload'::jsonb)->>'duplicate';",
                     payload=json.dumps(self.meeting, ensure_ascii=False))
        self.assertEqual(replay, 'true')
        valid = controlled_responses(['rate_limit', 'valid'], self.meeting)['outcome']
        self.assertEqual(self.record(valid), valid)
        self.assertEqual(self.read_saved(), valid['result'])

        # An in-flight completion under the same IDs must return the first accepted result.
        later = copy.deepcopy(valid)
        later['result']['actions'][0]['id'] = 'different-model-id'
        self.assertEqual(self.record(later), valid)
        self.assertEqual(self.record(failed), failed)
        self.assertEqual(self.read_saved(), valid['result'])

        for extraction in (valid['result'], self.read_saved()):
            actions = resolve_actions(self.meeting, extraction['actions'], USERS)
            sql("SELECT meeting_app.store_resolution(:'m', :'p', :'actions'::jsonb, '[]'::jsonb);",
                m=self.mid, p=self.pid, actions=json.dumps(actions, ensure_ascii=False))
            sql("SELECT meeting_app.sync_delivery(:'m', 'test-team', 'test-channel', :'users'::jsonb);",
                m=self.mid, users=json.dumps(USERS))
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.transcript_parts WHERE meeting_id=:'m';", m=self.mid), '1')
        self.assertEqual(sql("SELECT action_id FROM meeting_app.actions WHERE meeting_id=:'m';", m=self.mid), 'send-acts')
        self.assertEqual(sql("SELECT action_id FROM meeting_app.linear_deliveries WHERE meeting_id=:'m';",
                             m=self.mid), 'send-acts')


if __name__ == '__main__':
    unittest.main()
