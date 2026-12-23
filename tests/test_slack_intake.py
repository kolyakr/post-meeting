"""Recordings posted in Slack: choosing files and speakers, claiming once, reading video."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'tests'))
import configure_integration  # noqa: E402
from intake import convert_to_flac  # noqa: E402
from test_telemetry import admin, sql  # noqa: E402

CONFIG = {'team_id': 'team', 'channel_id': 'C1', 'assignable_users': {'ihor': 'linear-1'},
          'slack_intake': {'timezone': 'Europe/Kyiv', 'roster': {'ihor': 'Ігор', 'marta': 'Марта'},
                           'speakers': {'U1': 'marta'}}}
WORKFLOW = json.loads((ROOT / 'n8n/workflows/slack-recording.json').read_text(encoding='utf-8'))


def run_node(name, items, nodes):
    """Run a Code node's source with n8n's $input, $ and binary helper replaced."""
    if not shutil.which('node'):
        raise unittest.SkipTest('requires Node.js to run the exported n8n code')
    code = next(node for node in WORKFLOW['nodes'] if node['name'] == name)['parameters']['jsCode']
    script = ('const {code, items, nodes} = JSON.parse(require("fs").readFileSync(0, "utf8"));'
              'const wrap = list => ({first: () => list[0], all: () => list});'
              'const AsyncFunction = (async () => {}).constructor;'
              'const self = {helpers: {getBinaryDataBuffer: async i => Buffer.from(items[i].binary.data.bytes)}};'
              'new AsyncFunction("$input", "$", code).call(self, wrap(items), name => wrap(nodes[name]))'
              '.then(out => process.stdout.write(JSON.stringify(out)), e => { console.error(e.message); process.exit(1); });')
    result = subprocess.run(['node', '-e', script], input=json.dumps({'code': code, 'items': items, 'nodes': nodes}),
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return json.loads(result.stdout)


def media(name='clip.mp4', url='https://files.slack.com/files-pri/T1-F1/clip.mp4', **extra):
    return dict({'name': name, 'mimetype': 'video/mp4', 'mode': 'hosted', 'size': 10, 'url_private': url}, **extra)


class SlackRecordingTests(unittest.TestCase):
    loaded = {'Load delivery configuration': [{'json': {'config': CONFIG}}]}

    def find(self, *messages):
        return run_node('Find recordings', [{'json': {'ok': True, 'messages': list(messages)}}], self.loaded)

    def test_clip_speaker_is_the_person_who_posted_it(self):
        [item] = self.find({'ts': '10.1', 'user': 'U1', 'files': [media(subtype='slack_video')]},
                           {'ts': '11.1', 'user': 'U2', 'files': [media(subtype='slack_audio', mimetype='audio/mp4')]})
        self.assertEqual([r['files'][0]['speaker'] for r in item['json']['recordings']], ['marta', 'unknown'])

    def test_uploaded_meeting_has_no_guessed_speaker(self):
        [item] = self.find({'ts': '10.1', 'user': 'U1', 'files': [media('міт.mp4')]})
        self.assertEqual(item['json']['recordings'][0]['files'][0]['speaker'], 'unknown')

    def test_files_named_after_people_become_their_tracks(self):
        [item] = self.find({'ts': '10.1', 'user': 'U1', 'files': [media('ihor.flac'), media('Марта.m4a')]})
        self.assertEqual([f['speaker'] for f in item['json']['recordings'][0]['files']], ['ihor', 'marta'])

    def test_meeting_date_in_the_message_is_used(self):
        def start(text, ts='1798012800.5'):  # posted 2026-12-23 10:00 in Kyiv
            [item] = self.find({'ts': ts, 'user': 'U1', 'text': text, 'files': [media()]})
            return item['json']['recordings'][0]['started_at']
        self.assertEqual(start('Запис міту, 21.12.2026 10:00'), '2026-12-21T08:00:00.000Z')
        self.assertEqual(start('Міт 1.07.2026 о 09:30'), '2026-07-01T06:30:00.000Z')
        self.assertEqual(start('Міт 21.12.2026'), '2026-12-21T10:00:00.000Z')
        for text in ('Запис міту', 'Реліз 25.12.2026', 'Міт 31.02.2026', 'версія 1.2.3'):
            with self.subTest(text=text):
                self.assertIsNone(start(text))

    def test_other_messages_and_foreign_hosts_are_ignored(self):
        self.assertEqual(self.find(
            {'ts': '1.1', 'user': 'U1', 'text': 'привіт'},
            {'ts': '2.1', 'user': 'U1', 'files': [media('a.pdf', mimetype='application/pdf')]},
            {'ts': '3.1', 'bot_id': 'B1', 'files': [media()]},
            {'ts': '4.1', 'user': 'U1', 'files': [media(url='https://files.slack.com.evil.example/clip.mp4')]},
            {'ts': '5.1', 'user': 'U1', 'files': [media(mode='external')]}), [])

    def test_slack_error_stops_the_run(self):
        with self.assertRaisesRegex(RuntimeError, 'missing_scope'):
            run_node('Find recordings', [{'json': {'ok': False, 'error': 'missing_scope'}}], self.loaded)

    def test_only_the_claimed_message_is_downloaded(self):
        found = {'Find recordings': [{'json': {'channel': 'C1', 'recordings': [
            {'ts': '1.1', 'files': [{'url': 'a', 'size': 1, 'speaker': 'ihor'}]},
            {'ts': '2.1', 'files': [{'url': 'b', 'size': 1, 'speaker': 'marta'}]}]}}]}
        out = run_node('Select files', [{'json': {'claim': {'ts': '2.1', 'attempt': 1}}}], found)
        self.assertEqual([item['json']['url'] for item in out], ['b'])
        self.assertEqual(run_node('Select files', [{'json': {'claim': None}}], found), [])
        found['Find recordings'][0]['json']['recordings'][1]['files'][0]['size'] = 80000000
        with self.assertRaisesRegex(RuntimeError, '70 MB'):
            run_node('Select files', [{'json': {'claim': {'ts': '2.1', 'attempt': 1}}}], found)

    def test_download_becomes_a_form_style_request(self):
        nodes = dict(self.loaded, **{'Select files': [{'json': {'speaker': 'marta', 'ts': '1798012800.5'}}]})
        nodes['Select files'][0]['json']['started_at'] = '2026-12-21T08:00:00.000Z'
        [item] = run_node('Prepare recording', [{'binary': {'data': {'mimeType': 'video/mp4', 'bytes': 'abc'}}}], nodes)
        self.assertEqual(item['json']['recording']['metadata']['started_at'], '2026-12-21T08:00:00.000Z')
        nodes['Select files'][0]['json']['started_at'] = None
        [item] = run_node('Prepare recording', [{'binary': {'data': {'mimeType': 'video/mp4', 'bytes': 'abc'}}}], nodes)
        self.assertEqual(item['json']['recording'], {
            'metadata': {'started_at': '2026-12-23T08:00:00.500Z', 'timezone': 'Europe/Kyiv',
                         'roster': CONFIG['slack_intake']['roster']},
            'tracks': [{'speaker': 'marta', 'data': 'YWJj'}]})
        self.assertEqual(item['json']['channel_id'], 'C1')
        with self.assertRaisesRegex(RuntimeError, 'files:read'):
            run_node('Prepare recording', [{'binary': {'data': {'mimeType': 'text/html', 'bytes': '<html>'}}}], nodes)

    def test_workflow_routes_every_failure_to_the_claim(self):
        self.assertFalse(WORKFLOW['active'])
        for name in ('Select files', 'Download files', 'Prepare recording', 'Process recording'):
            node = next(node for node in WORKFLOW['nodes'] if node['name'] == name)
            self.assertEqual(node['onError'], 'continueErrorOutput')
            self.assertEqual(WORKFLOW['connections'][name]['main'][1][0]['node'], 'Mark failed')

    def test_configuration_accepts_only_known_speakers(self):
        self.assertEqual(configure_integration.validate(CONFIG), CONFIG)
        for change in ({'timezone': 'Nowhere/City'}, {'roster': {}}, {'speakers': {'U1': 'stranger'}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                configure_integration.validate(dict(CONFIG, slack_intake=dict(CONFIG['slack_intake'], **change)))

    @unittest.skipUnless(shutil.which('ffmpeg'), 'requires ffmpeg')
    def test_mp4_with_its_index_at_the_end_is_converted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'clip.mp4'
            subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc=d=1:s=64x64', '-f', 'lavfi',
                            '-i', 'sine=d=1', '-shortest', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(path)], check=True)
            content = path.read_bytes()
        self.assertGreater(content.index(b'moov'), content.index(b'mdat'))
        self.assertTrue(convert_to_flac(content).startswith(b'fLaC'))


class SlackClaimTests(unittest.TestCase):
    def setUp(self):
        self.channel = 'slack-test-' + uuid.uuid4().hex

    def tearDown(self):
        admin("DELETE FROM meeting_app.slack_recordings WHERE channel_id = :'c';", c=self.channel)

    def claim(self, *candidates):
        out = sql("SELECT meeting_app.claim_slack_recording(:'c', :'t'::jsonb);", c=self.channel, t=json.dumps(candidates))
        return json.loads(out) if out else None

    def finish(self, ts, succeeded):
        return json.loads(sql("SELECT meeting_app.finish_slack_recording(:'c', :'t', :'s'::boolean);",
                              c=self.channel, t=ts, s=str(succeeded).lower()))

    def test_each_recording_is_claimed_once_oldest_first(self):
        self.assertEqual(self.claim('20.1', '9.1'), {'ts': '9.1', 'attempt': 1})
        self.assertEqual(self.claim('20.1', '9.1'), {'ts': '20.1', 'attempt': 1})
        self.assertIsNone(self.claim('20.1', '9.1'))
        self.assertTrue(self.finish('9.1', True)['final'])
        self.assertIsNone(self.claim('20.1', '9.1'))

    def test_failed_recording_is_tried_three_times(self):
        finals = []
        for attempt in (1, 2, 3):
            self.assertEqual(self.claim('9.1')['attempt'], attempt)
            finals.append(self.finish('9.1', False)['final'])
        self.assertEqual(finals, [False, False, True])
        self.assertIsNone(self.claim('9.1'))

    def test_abandoned_claim_is_taken_over(self):
        self.claim('9.1')
        admin("UPDATE meeting_app.slack_recordings SET claimed_at = now() - interval '31 minutes' WHERE channel_id = :'c';", c=self.channel)
        self.assertEqual(self.claim('9.1')['attempt'], 2)


if __name__ == '__main__':
    unittest.main()
