"""Persist resolved commitments only against the stored transcript."""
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
from replay import replay, query
from test_telemetry import admin


def sql(statement, **variables):
    options = []
    for name, value in variables.items():
        options += ['-v', f'{name}={value}']
    return query(statement, *options)


class ResolutionHandoffTests(unittest.TestCase):
    def setUp(self):
        self.source = reference_payload()
        self.source['meeting_id'] = 'resolved-test-' + uuid.uuid4().hex
        self.mid, self.pid = self.source['meeting_id'], self.source['part_id']
        evidence = {cue['id']: cue for cue in self.source['cues']}
        self.actions = []
        for action in self.source['actions']:
            cue = evidence[action['cue_id']]
            self.actions.append(dict(action, quote=cue['text'], start_ms=cue['start_ms'],
                status='approved' if action['owner_id'] else 'needs_review',
                assignee_id='synthetic-olena' if action['owner_id'] else None,
                evidence_cue_ids=[action['cue_id']], review_reasons=[] if action['owner_id'] else ['owner missing or ambiguous']))
        self.decisions = [dict(d, quote=evidence[d['cue_id']]['text'], start_ms=evidence[d['cue_id']]['start_ms']) for d in self.source['decisions']]
        source = copy.deepcopy(self.source)
        source['actions'], source['decisions'] = [], []
        replay(source)

    def tearDown(self):
        admin("DELETE FROM meeting_app.resolution_outputs WHERE meeting_id=:'m'; DELETE FROM meeting_app.decisions WHERE meeting_id=:'m'; DELETE FROM meeting_app.actions WHERE meeting_id=:'m'; DELETE FROM meeting_app.cues WHERE meeting_id=:'m'; DELETE FROM meeting_app.transcript_parts WHERE meeting_id=:'m'; DELETE FROM meeting_app.meetings WHERE meeting_id=:'m';", m=self.mid)

    def save(self, actions=None, decisions=None):
        return json.loads(sql("SELECT meeting_app.store_resolution(:'m', :'p', :'actions'::jsonb, :'decisions'::jsonb);", m=self.mid, p=self.pid,
            actions=json.dumps(self.actions if actions is None else actions, ensure_ascii=False),
            decisions=json.dumps(self.decisions if decisions is None else decisions, ensure_ascii=False)))

    def test_store_is_idempotent_and_preserves_later_review(self):
        self.assertFalse(self.save()['duplicate'])
        admin("UPDATE meeting_app.actions SET status='approved', owner_id='ihor' WHERE meeting_id=:'m' AND action_id='reconcile-balances';", m=self.mid)
        self.assertTrue(self.save()['duplicate'])
        self.assertEqual(sql("SELECT status || '|' || owner_id FROM meeting_app.actions WHERE meeting_id=:'m' AND action_id='reconcile-balances';", m=self.mid), 'approved|ihor')
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.decisions WHERE meeting_id=:'m';", m=self.mid), '1')
        snapshot=json.loads(admin("SELECT actions FROM meeting_app.resolution_outputs WHERE meeting_id=:'m';", m=self.mid))
        self.assertEqual(snapshot[0]['owner_wording'], 'Я')

    def test_changed_retry_and_bad_evidence_are_rejected_without_partial_writes(self):
        invalid=copy.deepcopy(self.actions)
        invalid[1]['quote']='invented quotation'
        with self.assertRaises(subprocess.CalledProcessError): self.save(invalid)
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.actions WHERE meeting_id=:'m';", m=self.mid), '0')
        self.save()
        invalid=copy.deepcopy(self.actions)
        invalid[0]['description']='different action'
        with self.assertRaises(subprocess.CalledProcessError): self.save(invalid)

    def test_decision_only_and_unknown_evidence(self):
        invalid=copy.deepcopy(self.decisions)
        invalid[0]['cue_id']='unknown'
        with self.assertRaises(subprocess.CalledProcessError): self.save([], invalid)
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.decisions WHERE meeting_id=:'m';", m=self.mid), '0')
        self.save([], self.decisions)
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.actions WHERE meeting_id=:'m';", m=self.mid), '0')
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.decisions WHERE meeting_id=:'m';", m=self.mid), '1')

    def test_ambiguous_actions_need_a_reason_and_text_fields_must_be_strings(self):
        invalid=copy.deepcopy(self.actions)
        invalid[1]['review_reasons']=[]
        with self.assertRaises(subprocess.CalledProcessError): self.save(invalid)
        invalid=copy.deepcopy(self.actions)
        invalid[0]['description']=42
        with self.assertRaises(subprocess.CalledProcessError): self.save(invalid)
        self.assertEqual(sql("SELECT count(*) FROM meeting_app.actions WHERE meeting_id=:'m';", m=self.mid), '0')


if __name__ == '__main__':
    unittest.main()
