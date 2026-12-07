"""Generate the delivery-state reconciliation subworkflow."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'n8n/workflows/delivery-handoff.json'
nodes = [
    {'id': 'start', 'name': 'Receive meeting', 'type': 'n8n-nodes-base.executeWorkflowTrigger',
     'typeVersion': 1.1, 'position': [0, 0], 'parameters': {'inputSource': 'passthrough'}},
    {'id': 'sync', 'name': 'Reconcile delivery', 'type': 'n8n-nodes-base.postgres', 'typeVersion': 2.6,
     'position': [240, 0], 'credentials': {'postgres': {'id': 'PostMeetingDb', 'name': 'Post-meeting database'}},
     'parameters': {'operation': 'executeQuery',
                    'query': 'SELECT meeting_app.sync_delivery($1, $2, $3, $4::jsonb) AS delivery',
                    'options': {'queryReplacement': '={{ [$json.meeting_id, $json.team_id, $json.channel_id, JSON.stringify($json.assignable_users)] }}'}}},
]
workflow = {'id': 'PostMeetingDeliveryHandoff', 'name': 'Post-meeting · Reconcile delivery', 'active': False,
            'settings': {'executionOrder': 'v1', 'saveDataSuccessExecution': 'none', 'saveDataErrorExecution': 'none',
                         'saveManualExecutions': False}, 'nodes': nodes,
            'connections': {'Receive meeting': {'main': [[{'node': 'Reconcile delivery', 'type': 'main', 'index': 0}]]}}}
serialized = json.dumps(workflow, ensure_ascii=False, indent=2) + '\n'
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--check', action='store_true')
if parser.parse_args().check:
    if not OUTPUT.exists() or OUTPUT.read_text(encoding='utf-8') != serialized:
        sys.exit('Delivery handoff workflow export is stale. Run make workflow.')
else:
    OUTPUT.write_text(serialized, encoding='utf-8')
