"""Persist normalized transcript evidence without creating commitments."""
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
from replay import query
from test_telemetry import admin


def sql(statement, **variables):
    options=[]
    for key,value in variables.items(): options += ['-v', f'{key}={value}']
    return query(statement, *options)


class TranscriptHandoffTests(unittest.TestCase):
    def setUp(self):
        fixture=reference_payload()
        self.payload={k:fixture[k] for k in ('version','meeting_id','part_id','started_at','timezone','roster','cues')}
        self.payload['meeting_id']='transcript-test-'+uuid.uuid4().hex
        self.mid=self.payload['meeting_id']

    def tearDown(self):
        admin("DELETE FROM meeting_app.cues WHERE meeting_id=:'m'; DELETE FROM meeting_app.transcript_parts WHERE meeting_id=:'m'; DELETE FROM meeting_app.meetings WHERE meeting_id=:'m';", m=self.mid)

    def save(self, payload=None):
        return json.loads(sql("SELECT meeting_app.store_transcript(:'payload'::jsonb);", payload=json.dumps(self.payload if payload is None else payload, ensure_ascii=False)))

    def test_normalized_transcript_is_reused_and_no_actions_are_created(self):
        self.assertFalse(self.save()['duplicate'])
        self.assertTrue(self.save()['duplicate'])
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.cues WHERE meeting_id=:'m';",m=self.mid),'4')
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.actions WHERE meeting_id=:'m';",m=self.mid),'0')
        changed=copy.deepcopy(self.payload)
        changed['cues'][0]['text']='changed'
        with self.assertRaises(subprocess.CalledProcessError): self.save(changed)

    def test_invalid_cue_cannot_leave_partial_transcript(self):
        bad=copy.deepcopy(self.payload)
        bad['cues'][2]['end_ms']=bad['cues'][2]['start_ms']
        with self.assertRaises(subprocess.CalledProcessError): self.save(bad)
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.meetings WHERE meeting_id=:'m';",m=self.mid),'0')


if __name__ == '__main__': unittest.main()
