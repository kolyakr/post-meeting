"""Compare telemetry with synthetic stored workflow state."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from fixture import reference_payload
from replay import query, replay


def sql(statement, **variables):
    options = []
    for key, value in variables.items():
        options += ['-v', f'{key}={value}']
    return query(statement, *options)


def admin(statement, **variables):
    options = []
    for key, value in variables.items():
        options += ['-v', f'{key}={value}']
    return subprocess.run(['docker', '--context', 'orbstack', 'compose', 'exec', '-T', 'postgres',
                           'psql', '-XqAt', '-v', 'ON_ERROR_STOP=1', '-U', 'postgres', '-d', 'meetings', *options],
                          input=statement, text=True, capture_output=True, check=True).stdout.strip()


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.mid = 'telemetry-test-' + uuid.uuid4().hex

    def tearDown(self):
        admin("DELETE FROM meeting_app.linear_deliveries WHERE meeting_id=:'m'; DELETE FROM meeting_app.slack_recaps WHERE meeting_id=:'m'; DELETE FROM meeting_app.processing_runs WHERE meeting_id=:'m'; DELETE FROM meeting_app.decisions WHERE meeting_id=:'m'; DELETE FROM meeting_app.actions WHERE meeting_id=:'m'; DELETE FROM meeting_app.cues WHERE meeting_id=:'m'; DELETE FROM meeting_app.transcript_parts WHERE meeting_id=:'m'; DELETE FROM meeting_app.meetings WHERE meeting_id=:'m';", m=self.mid)

    def test_metrics_reflect_stored_rows_and_completed_duration(self):
        fixture = reference_payload()
        fixture['meeting_id'] = self.mid
        replay(fixture)
        mid, pid = fixture['meeting_id'], fixture['part_id']
        sql("INSERT INTO meeting_app.processing_runs(meeting_id, part_id, started_at, completed_at) VALUES (:'m', :'p', '2026-12-01T10:00:00Z', '2026-12-01T10:00:12Z');", m=mid, p=pid)
        metrics = json.loads(sql("SELECT row_to_json(v) FROM meeting_app.meeting_telemetry v WHERE meeting_id = :'m';", m=mid))
        self.assertEqual(metrics['pending_reviews'], 1)
        self.assertEqual(metrics['delivery_failures'], 0)
        self.assertEqual(float(metrics['processing_seconds']), 12)
        admin("INSERT INTO meeting_app.linear_deliveries(meeting_id, part_id, action_id, team_id, assignee_id, status) VALUES (:'m', :'p', 'reconcile-balances', 'test-team', 'test-assignee', 'failed'); INSERT INTO meeting_app.slack_recaps(meeting_id, channel, status, content) VALUES (:'m', 'test-channel', 'failed', '{}'::jsonb);", m=mid, p=pid)
        metrics = json.loads(sql("SELECT row_to_json(v) FROM meeting_app.meeting_telemetry v WHERE meeting_id = :'m';", m=mid))
        self.assertEqual(metrics['delivery_failures'], 2)

    def test_no_processing_run_has_no_duration(self):
        fixture = reference_payload()
        fixture['meeting_id'] = self.mid
        replay(fixture)
        metrics = json.loads(sql("SELECT row_to_json(v) FROM meeting_app.meeting_telemetry v WHERE meeting_id = :'m';", m=fixture['meeting_id']))
        self.assertIsNone(metrics['processing_seconds'])

    def test_dashboard_uses_telemetry_view(self):
        dashboard = json.loads((ROOT / 'grafana/provisioning/dashboards/json/meetings.json').read_text())
        sql_text = ' '.join(target.get('rawSql', '') for panel in dashboard['panels'] for target in panel.get('targets', []))
        self.assertIn('meeting_app.meeting_telemetry', sql_text)
        for name in ('processing_seconds', 'pending_reviews', 'delivery_failures'):
            self.assertIn(name, sql_text)


if __name__ == '__main__':
    unittest.main()
