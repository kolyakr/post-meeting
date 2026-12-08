"""Exercise the database handoff and existing workers with synthetic providers."""
import json
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from fixture import reference_payload
from replay import replay, query
import linear_worker
import slack_worker
import delivery_cycle
import delivery_service
import configure_integration
from test_linear_recovery import FakeLinear
from test_slack_recovery import FakeSlack
from test_telemetry import admin


def sql(statement, **variables):
    options = []
    for key, value in variables.items():
        options += ['-v', f'{key}={value}']
    return query(statement, *options)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.payload = reference_payload()
        self.payload['meeting_id'] = 'handoff-test-' + uuid.uuid4().hex
        self.mid = self.payload['meeting_id']
        self.pid = self.payload['part_id']
        self.linear, self.slack = FakeLinear(), FakeSlack()

    def tearDown(self):
        admin("DELETE FROM meeting_app.linear_delivery_attempts WHERE issue_uuid IN (SELECT issue_uuid FROM meeting_app.linear_deliveries WHERE meeting_id=:'m'); DELETE FROM meeting_app.slack_recap_attempts WHERE meeting_id=:'m'; DELETE FROM meeting_app.linear_deliveries WHERE meeting_id=:'m'; DELETE FROM meeting_app.slack_recaps WHERE meeting_id=:'m'; DELETE FROM meeting_app.resolution_outputs WHERE meeting_id=:'m'; DELETE FROM meeting_app.decisions WHERE meeting_id=:'m'; DELETE FROM meeting_app.actions WHERE meeting_id=:'m'; DELETE FROM meeting_app.cues WHERE meeting_id=:'m'; DELETE FROM meeting_app.transcript_parts WHERE meeting_id=:'m'; DELETE FROM meeting_app.meetings WHERE meeting_id=:'m';", m=self.mid)

    def sync(self, mapping=None):
        return json.loads(sql("SELECT meeting_app.sync_delivery(:'m', :'team', :'channel', :'mapping'::jsonb);", m=self.mid, team='synthetic-team', channel='synthetic-channel', mapping=json.dumps(mapping if mapping is not None else {'olena':'linear-olena', 'ihor':'linear-ihor'})))

    def test_approved_items_and_review_update_one_recap(self):
        replay(self.payload)
        self.sync()
        self.assertEqual(linear_worker.run_once(self.linear, 'test', self.mid)['status'], 'delivered')
        self.sync()
        first = slack_worker.run_once(self.slack, 'test', self.mid)['ts']
        self.assertIn('Pending review: 1', self.slack.text(first))
        self.assertIn('TST-1', self.slack.text(first))
        admin("UPDATE meeting_app.actions SET status='approved', owner_id='ihor' WHERE meeting_id=:'m' AND action_id='reconcile-balances';", m=self.mid)
        self.sync()
        self.assertEqual(linear_worker.run_once(self.linear, 'test', self.mid)['status'], 'delivered')
        self.sync()
        self.assertEqual(slack_worker.run_once(self.slack, 'test', self.mid)['ts'], first)
        text = self.slack.text(first)
        self.assertIn('TST-1', text)
        self.assertIn('TST-2', text)
        self.assertIn('Pending review: 0', text)
        self.sync()
        self.assertIsNone(linear_worker.run_once(self.linear, 'test', self.mid))
        self.assertIsNone(slack_worker.run_once(self.slack, 'test', self.mid))
        self.assertEqual(len(self.slack.posts), 1)

    def test_decision_only_creates_recap_without_linear_issue(self):
        self.payload['actions'] = []
        replay(self.payload)
        config = {'team_id': 'synthetic-team', 'channel_id': 'synthetic-channel', 'assignable_users': {}}
        result = delivery_cycle.run_cycle(self.mid, config, self.linear, self.slack, worker_id='test')
        self.assertEqual(result['linear'], [])
        self.assertIn('Звітуємо щотижня.', self.slack.text(result['slack']['ts']))
        self.assertEqual(len(self.slack.posts), 1)

    def test_delivery_includes_all_stored_correction_evidence(self):
        replay(self.payload)
        admin("INSERT INTO meeting_app.resolution_outputs(meeting_id,part_id,actions,decisions) VALUES (:'m',:'p', '[{\"id\":\"missing-documents\",\"evidence_cue_ids\":[\"1\",\"3\"]}]'::jsonb, '[]'::jsonb);", m=self.mid, p=self.pid)
        config = {'team_id': 'synthetic-team', 'channel_id': 'synthetic-channel',
                  'assignable_users': {'olena': 'linear-olena'}}
        delivery_cycle.run_cycle(self.mid, config, self.linear, self.slack, worker_id='test')
        description = self.linear.create_calls[0]['description']
        self.assertIn(self.payload['cues'][0]['text'], description)
        self.assertIn(self.payload['cues'][2]['text'], description)
        self.assertIn(str(self.payload['cues'][2]['start_ms']), description)

    def test_invalid_stored_supporting_evidence_blocks_remote_create(self):
        replay(self.payload)
        admin("INSERT INTO meeting_app.resolution_outputs(meeting_id,part_id,actions,decisions) VALUES (:'m',:'p', '[{\"id\":\"missing-documents\",\"evidence_cue_ids\":[\"1\",\"missing\"]}]'::jsonb, '[]'::jsonb);", m=self.mid, p=self.pid)
        config = {'team_id': 'synthetic-team', 'channel_id': 'synthetic-channel',
                  'assignable_users': {'olena': 'linear-olena'}}
        with self.assertRaises(subprocess.CalledProcessError):
            delivery_cycle.run_cycle(self.mid, config, self.linear, self.slack, worker_id='test')
        self.assertEqual(self.linear.create_calls, [])
        self.assertEqual(len(self.slack.posts), 0)

    def test_missing_action_in_resolution_snapshot_blocks_remote_create(self):
        replay(self.payload)
        admin("INSERT INTO meeting_app.resolution_outputs(meeting_id,part_id,actions,decisions) VALUES (:'m',:'p', '[]'::jsonb, '[]'::jsonb);", m=self.mid, p=self.pid)
        config = {'team_id': 'synthetic-team', 'channel_id': 'synthetic-channel',
                  'assignable_users': {'olena': 'linear-olena'}}
        with self.assertRaises(subprocess.CalledProcessError):
            delivery_cycle.run_cycle(self.mid, config, self.linear, self.slack, worker_id='test')
        self.assertEqual(self.linear.create_calls, [])

    def test_delivery_cycle_refreshes_same_recap_after_review(self):
        replay(self.payload)
        config = {'team_id': 'synthetic-team', 'channel_id': 'synthetic-channel',
                  'assignable_users': {'olena': 'linear-olena', 'ihor': 'linear-ihor'}}
        delivery_cycle.run_cycle(self.mid, config, self.linear, self.slack, worker_id='test')
        first = next(iter(self.slack.messages))
        self.assertIn('TST-1', self.slack.text(first))
        self.assertIn('Pending review: 1', self.slack.text(first))
        admin("UPDATE meeting_app.actions SET status='approved', owner_id='ihor' WHERE meeting_id=:'m' AND action_id='reconcile-balances';", m=self.mid)
        delivery_cycle.run_cycle(self.mid, config, self.linear, self.slack, worker_id='test')
        self.assertEqual(len(self.slack.posts), 1)
        self.assertIn('TST-2', self.slack.text(first))
        self.assertIn('Pending review: 0', self.slack.text(first))

    def test_all_meeting_cycle_continues_after_one_meeting_fails(self):
        seen = []
        def cycle(meeting, config, linear, slack, worker_id):
            seen.append(meeting)
            if meeting == 'broken':
                raise ValueError('sensitive provider detail')
            return {'meeting_id': meeting, 'result': 'delivered'}
        result = delivery_cycle.run_all_cycles({'team_id': 'team', 'channel_id': 'channel', 'assignable_users': {}},
                                               object(), object(), 'test',
                                               meetings=lambda config: ['broken', 'healthy'], cycle=cycle)
        self.assertEqual(seen, ['broken', 'healthy'])
        self.assertEqual(result[0], {'meeting_id': 'broken', 'error': 'ValueError'})
        self.assertEqual(result[1]['result'], 'delivered')

    @patch('delivery_service.subprocess.run')
    def test_container_database_query_passes_values_as_psql_variables(self, run):
        run.return_value.stdout = 'ok\n'
        with patch.dict('os.environ', {'WORKFLOW_DB_PASSWORD': 'synthetic-password'}):
            result = delivery_service.direct_query("SELECT :'value';", '-v', "value=quoted ' input")
        self.assertEqual(result, 'ok')
        args, kwargs = run.call_args
        self.assertIn("value=quoted ' input", args[0])
        self.assertEqual(kwargs['input'], "SELECT :'value';")
        self.assertEqual(kwargs['env']['PGPASSWORD'], 'synthetic-password')
        self.assertNotIn('synthetic-password', args[0])

    def test_all_meeting_cycle_only_discovers_matching_destinations(self):
        replay(self.payload)
        self.sync()
        config = {'team_id': 'synthetic-team', 'channel_id': 'synthetic-channel', 'assignable_users': {}}
        self.assertIn(self.mid, delivery_cycle.active_meetings(config))
        self.assertNotIn(self.mid, delivery_cycle.active_meetings(dict(config, team_id='other-team')))
        self.assertNotIn(self.mid, delivery_cycle.active_meetings(dict(config, channel_id='other-channel')))
        with self.assertRaises(subprocess.CalledProcessError):
            sql("SELECT meeting_app.sync_delivery(:'m', 'synthetic-team', 'other-channel', '{}'::jsonb);", m=self.mid)

    def test_all_meeting_cycle_updates_recap_after_review(self):
        replay(self.payload)
        self.sync()
        config = {'team_id': 'synthetic-team', 'channel_id': 'synthetic-channel',
                  'assignable_users': {'olena': 'linear-olena', 'ihor': 'linear-ihor'}}
        first = delivery_cycle.run_all_cycles(config, self.linear, self.slack, 'test')
        self.assertEqual(first[0]['meeting_id'], self.mid)
        ts = next(iter(self.slack.messages))
        self.assertIn('Pending review: 1', self.slack.text(ts))
        admin("UPDATE meeting_app.actions SET status='approved', owner_id='ihor' WHERE meeting_id=:'m' AND action_id='reconcile-balances';", m=self.mid)
        delivery_cycle.run_all_cycles(config, self.linear, self.slack, 'test')
        self.assertEqual(len(self.slack.posts), 1)
        self.assertIn('TST-2', self.slack.text(ts))
        self.assertIn('Pending review: 0', self.slack.text(ts))

    def test_real_review_transaction_drives_delivery_and_recap(self):
        if admin("SELECT to_regprocedure('meeting_app.submit_review(text,text,text,text,uuid,integer,text,text,text,date)') IS NOT NULL;") != 't':
            self.skipTest('requires the chair-review migration')
        chair = 'handoff-chair-' + uuid.uuid4().hex
        submission = str(uuid.uuid4())
        admin("INSERT INTO meeting_app.review_chairs(user_id) VALUES (:'u');", u=chair)
        try:
            replay(self.payload)
            config = {'team_id': 'synthetic-team', 'channel_id': 'synthetic-channel',
                      'assignable_users': {'olena': 'linear-olena', 'ihor': 'linear-ihor'}}
            delivery_cycle.run_cycle(self.mid, config, self.linear, self.slack, worker_id='test')
            ts = next(iter(self.slack.messages))
            result = json.loads(sql("SELECT meeting_app.submit_review(:'m', :'p', 'reconcile-balances', :'actor', :'submission'::uuid, 0, 'approve', 'Звірити залишки', 'ihor', '2026-11-30'::date);",
                                    m=self.mid, p=self.pid, actor=chair, submission=submission))
            self.assertEqual((result['status'], result['owner_id']), ('approved', 'ihor'))
            delivery_cycle.run_cycle(self.mid, config, self.linear, self.slack, worker_id='test')
            self.assertEqual(len(self.slack.posts), 1)
            self.assertIn('TST-2', self.slack.text(ts))
            self.assertIn('Pending review: 0', self.slack.text(ts))
            self.assertEqual(admin("SELECT actor_id FROM meeting_app.review_audit WHERE submission_id=:'s'::uuid;", s=submission), chair)
        finally:
            admin("DELETE FROM meeting_app.review_audit WHERE submission_id=:'s'::uuid; DELETE FROM meeting_app.review_submissions WHERE submission_id=:'s'::uuid; DELETE FROM meeting_app.review_versions WHERE meeting_id=:'m'; DELETE FROM meeting_app.review_chairs WHERE user_id=:'u';", s=submission, m=self.mid, u=chair)

    def test_delivery_cycle_leaves_uncertain_result_for_a_later_cycle(self):
        replay(self.payload)
        linear = FakeLinear(create=['lost'])
        config = {'team_id': 'synthetic-team', 'channel_id': 'synthetic-channel',
                  'assignable_users': {'olena': 'linear-olena'}}
        result = delivery_cycle.run_cycle(self.mid, config, linear, self.slack, worker_id='test')
        self.assertEqual(result['linear'][-1]['status'], 'uncertain')
        self.assertEqual(len(linear.create_calls), 1)
        self.assertEqual(len(linear.find_calls), 0)
        self.assertIsNone(result['slack'])
        self.assertEqual(len(self.slack.posts), 0)
        delivery_cycle.run_cycle(self.mid, config, linear, self.slack, worker_id='test')
        self.assertEqual(len(linear.create_calls), 1)
        self.assertEqual(len(linear.find_calls), 1)
        self.assertEqual(len(self.slack.posts), 1)

    def test_bounded_batch_defers_recap_until_all_issues_are_delivered(self):
        replay(self.payload)
        admin("UPDATE meeting_app.actions SET status='approved', owner_id='ihor' WHERE meeting_id=:'m' AND action_id='reconcile-balances';", m=self.mid)
        config = {'team_id': 'synthetic-team', 'channel_id': 'synthetic-channel',
                  'assignable_users': {'olena': 'linear-olena', 'ihor': 'linear-ihor'}}
        first = delivery_cycle.run_cycle(self.mid, config, self.linear, self.slack, worker_id='test', max_actions=1)
        self.assertEqual(first['recap']['awaiting_delivery'], 1)
        self.assertIsNone(first['slack'])
        self.assertEqual(len(self.slack.posts), 0)
        delivery_cycle.run_cycle(self.mid, config, self.linear, self.slack, worker_id='test', max_actions=1)
        self.assertEqual(len(self.slack.posts), 1)
        text = next(iter(self.slack.messages.values()))['text']
        self.assertIn('TST-1', text)
        self.assertIn('TST-2', text)

    def test_missing_mapping_rolls_back_delivery_and_recap(self):
        replay(self.payload)
        admin("UPDATE meeting_app.actions SET status='approved', owner_id='ihor' WHERE meeting_id=:'m' AND action_id='reconcile-balances';", m=self.mid)
        with self.assertRaises(subprocess.CalledProcessError):
            self.sync({'olena': 'linear-olena'})
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.linear_deliveries WHERE meeting_id=:'m';", m=self.mid), '0')
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.slack_recaps WHERE meeting_id=:'m';", m=self.mid), '0')

    def test_empty_source_evidence_blocks_all_delivery(self):
        replay(self.payload)
        admin("UPDATE meeting_app.cues SET original_text='' WHERE meeting_id=:'m' AND cue_id='1';", m=self.mid)
        with self.assertRaises(subprocess.CalledProcessError):
            self.sync()
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.linear_deliveries WHERE meeting_id=:'m';", m=self.mid), '0')
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.slack_recaps WHERE meeting_id=:'m';", m=self.mid), '0')

    def test_handoff_workflow_exports_a_parameterized_subworkflow(self):
        subprocess.run([sys.executable, str(ROOT / 'n8n/build_integration.py'), '--check'], check=True)
        workflow = json.loads((ROOT / 'n8n/workflows/delivery-handoff.json').read_text())
        self.assertTrue(any(n['type'] == 'n8n-nodes-base.executeWorkflowTrigger' for n in workflow['nodes']))
        database = next(n for n in workflow['nodes'] if n['type'] == 'n8n-nodes-base.postgres')
        self.assertIn('meeting_app.sync_delivery($1, $2, $3, $4::jsonb)', database['parameters']['query'])

    def test_pipeline_calls_extraction_and_resolution_before_delivery(self):
        workflow = json.loads((ROOT / 'n8n/workflows/meeting-pipeline.json').read_text())
        names = [node['name'] for node in workflow['nodes']]
        self.assertLess(names.index('Store transcript'), names.index('Extract commitments'))
        self.assertLess(names.index('Extract commitments'), names.index('Resolve candidates'))
        self.assertLess(names.index('Resolve candidates'), names.index('Store resolution'))
        self.assertLess(names.index('Store resolution'), names.index('Reconcile delivery'))

    def test_recording_pipeline_calls_intake_before_transcript_pipeline(self):
        workflow = json.loads((ROOT / 'n8n/workflows/recording-pipeline.json').read_text())
        nodes = workflow['nodes']
        names = [node['name'] for node in nodes]
        self.assertLess(names.index('Transcribe recording'), names.index('Process transcript'))
        intake = next(node for node in nodes if node['name'] == 'Transcribe recording')
        self.assertEqual(intake['parameters']['url'], 'http://intake:8080/recording')
        pipeline = next(node for node in nodes if node['name'] == 'Process transcript')
        self.assertEqual(pipeline['parameters']['workflowId'], 'PostMeetingPipeline')

    def test_integrated_form_uses_operator_configuration(self):
        workflow = json.loads((ROOT / 'n8n/workflows/integrated-recording-form.json').read_text())
        nodes = workflow['nodes']
        form = next(node for node in nodes if node['type'] == 'n8n-nodes-base.formTrigger')
        self.assertEqual(form['parameters']['authentication'], 'n8nUserAuth')
        self.assertFalse(workflow['active'])
        names = [node['name'] for node in nodes]
        self.assertLess(names.index('Load delivery configuration'), names.index('Process recording'))
        config = next(node for node in nodes if node['name'] == 'Load delivery configuration')
        self.assertIn('meeting_app.integration_config()', config['parameters']['query'])
        pipeline = next(node for node in nodes if node['name'] == 'Process recording')
        self.assertEqual(pipeline['parameters']['workflowId'], 'PostMeetingRecordingPipeline')
        fields = form['parameters']['formFields']['values']
        self.assertFalse({'team_id', 'channel_id', 'assignable_users'} & {field['fieldName'] for field in fields})

    def test_integrated_form_template_matches_intake_stage(self):
        stage_path = Path(os.environ.get('POST_MEETING_INTAKE_WORKFLOW', ROOT / 'n8n/workflows/recording-intake.json'))
        if not stage_path.exists():
            self.skipTest('requires the recording-intake branch')
        stage = json.loads(stage_path.read_text())
        expected = [next(node for node in stage['nodes'] if node['name'] == name)
                    for name in ('Upload recording', 'Prepare tracks')]
        template = json.loads((ROOT / 'n8n/integration-form-template.json').read_text())
        self.assertEqual(template, expected, 'Update the integration form template when the intake form changes')

    def test_operator_configuration_is_readable_but_not_writable_by_workflow(self):
        privileges = admin("SELECT has_table_privilege('meeting_writer', 'meeting_app.integration_settings', 'INSERT'), has_table_privilege('meeting_writer', 'meeting_app.integration_settings', 'UPDATE'), has_function_privilege('meeting_writer', 'meeting_app.integration_config()', 'EXECUTE');")
        self.assertEqual(privileges, 'f|f|t')
        configured = admin("BEGIN; DELETE FROM meeting_app.integration_settings; INSERT INTO meeting_app.integration_settings(singleton, config) VALUES (true, '{\"team_id\":\"synthetic-team\",\"channel_id\":\"synthetic-channel\",\"assignable_users\":{}}'); SET LOCAL ROLE meeting_writer; SELECT meeting_app.integration_config(); ROLLBACK;")
        self.assertEqual(json.loads(configured)['team_id'], 'synthetic-team')
        with self.assertRaises(subprocess.CalledProcessError):
            admin("BEGIN; DELETE FROM meeting_app.integration_settings; SET LOCAL ROLE meeting_writer; SELECT meeting_app.integration_config(); ROLLBACK;")
        with self.assertRaises(subprocess.CalledProcessError):
            admin("BEGIN; DELETE FROM meeting_app.integration_settings; INSERT INTO meeting_app.integration_settings(config) VALUES ('{}'); ROLLBACK;")

    def test_operator_configuration_rejects_missing_or_invalid_destinations(self):
        valid = {'team_id': 'team', 'channel_id': 'channel', 'assignable_users': {'olena': 'user'}}
        self.assertEqual(configure_integration.validate(valid), valid)
        for invalid in ({}, dict(valid, team_id=' '), dict(valid, assignable_users={'olena': ''}),
                        dict(valid, assignable_users={'olena': 3}), dict(valid, unexpected=True)):
            with self.subTest(config=invalid), self.assertRaises(ValueError):
                configure_integration.validate(invalid)

    def test_intake_result_is_accepted_by_transcript_store(self):
        # The intake branch supplies this module when the stages are integrated.
        # A synthetic recording must produce evidence accepted unchanged by the
        # real transcript store; an identical retry must remain idempotent.
        path = Path(os.environ.get('POST_MEETING_INTAKE_MODULE', ROOT / 'scripts/intake.py'))
        if not path.exists():
            self.skipTest('requires the recording-intake branch')
        spec = importlib.util.spec_from_file_location('integration_intake', path)
        intake = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(intake)
        metadata = {'started_at': '2026-11-23T10:00:00+02:00',
                    'timezone': 'Europe/Kyiv', 'roster': {'olena': 'Олена'}}
        tracks = [{'speaker': 'olena', 'content': ('synthetic audio ' + uuid.uuid4().hex).encode()}]
        response = {'segments': [{'start': 1.0, 'end': 2.0,
                                  'no_speech_prob': 0.01, 'text': 'Підготую звіт.'}]}
        result = intake.process_recording(metadata, tracks, lambda upload: {},
                                          lambda content: content, lambda content: response,
                                          lambda identity, reason: self.fail(reason), 1000, 0.6)
        self.mid, self.pid = result['meeting_id'], result['part_id']
        try:
            stored = json.loads(sql("SELECT meeting_app.store_transcript(:'payload'::jsonb);",
                                    payload=json.dumps(result, ensure_ascii=False)))
            self.assertFalse(stored['duplicate'])
            self.assertEqual(sql("SELECT original_text FROM meeting_app.cues WHERE meeting_id=:'m' AND part_id=:'p';",
                                 m=self.mid, p=self.pid), 'Підготую звіт.')
            duplicate = json.loads(sql("SELECT meeting_app.store_transcript(:'payload'::jsonb);",
                                       payload=json.dumps(result, ensure_ascii=False)))
            self.assertTrue(duplicate['duplicate'])
        finally:
            admin("DELETE FROM meeting_app.cues WHERE meeting_id=:'m' AND part_id=:'p'; DELETE FROM meeting_app.transcript_parts WHERE meeting_id=:'m' AND part_id=:'p'; DELETE FROM meeting_app.meetings WHERE meeting_id=:'m';", m=self.mid, p=self.pid)


if __name__ == '__main__':
    unittest.main()
