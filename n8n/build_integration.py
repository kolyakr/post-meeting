"""Generate the transcript and delivery integration workflows."""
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
                    'query': (
                        "SELECT CASE WHEN $6::text = 'none' THEN meeting_app.sync_delivery($1, $2, $3, $4::jsonb) "
                        "ELSE meeting_app.finish_transcript_event($1, $5, $6::text::uuid, $2, $3, $4::jsonb) "
                        "END AS delivery"
                    ),
                    'options': {'queryReplacement': '={{ [$json.meeting_id, $json.team_id, $json.channel_id, JSON.stringify($json.assignable_users), $json.part_id ?? "standalone", $json.claim_token ?? "none"] }}'}}},
]
workflow = {'id': 'PostMeetingDeliveryHandoff', 'name': 'Post-meeting · Reconcile delivery', 'active': False,
            'settings': {'executionOrder': 'v1', 'saveDataSuccessExecution': 'none', 'saveDataErrorExecution': 'none',
                         'saveManualExecutions': False}, 'nodes': nodes,
            'connections': {'Receive meeting': {'main': [[{'node': 'Reconcile delivery', 'type': 'main', 'index': 0}]]}}}
def pg(node_id, name, position, query, replacement):
    return {'id': node_id, 'name': name, 'type': 'n8n-nodes-base.postgres', 'typeVersion': 2.6,
            'position': position, 'credentials': {'postgres': {'id': 'PostMeetingDb', 'name': 'Post-meeting database'}},
            'parameters': {'operation': 'executeQuery', 'query': query,
                           'options': {'queryReplacement': replacement}}}


def code(node_id, name, position, source):
    return {'id': node_id, 'name': name, 'type': 'n8n-nodes-base.code', 'typeVersion': 2,
            'position': position, 'parameters': {'jsCode': source}}


def call(node_id, name, position, workflow_id):
    return {'id': node_id, 'name': name, 'type': 'n8n-nodes-base.executeWorkflow', 'typeVersion': 1,
            'position': position, 'parameters': {'source': 'database', 'workflowId': workflow_id,
                                                 'options': {'waitForSubWorkflow': True}}}


def condition(node_id, name, position, value, expected):
    return {'id': node_id, 'name': name, 'type': 'n8n-nodes-base.if', 'typeVersion': 2.2,
            'position': position, 'parameters': {'conditions': {
                'options': {'caseSensitive': True, 'leftValue': '', 'typeValidation': 'strict'},
                'conditions': [{'id': node_id, 'leftValue': value, 'rightValue': expected,
                                'operator': {'type': 'string', 'operation': 'equals'}}],
                'combinator': 'and',
            }, 'options': {}}}


pipeline_nodes = [
    {'id': 'receive', 'name': 'Receive normalized transcript', 'type': 'n8n-nodes-base.executeWorkflowTrigger',
     'typeVersion': 1.1, 'position': [0, 0], 'parameters': {'inputSource': 'passthrough'}},
    code('capture', 'Capture configuration', [220, 0],
         "const input = $input.first().json; if (!input.transcript || !input.team_id || !input.channel_id || !input.assignable_users) throw new Error('Missing trusted integration configuration'); return [{json: input}];"),
    pg('transcript', 'Store transcript', [440, 0], 'SELECT meeting_app.claim_transcript_event($1::jsonb) AS event',
       "={{ [JSON.stringify($('Capture configuration').first().json.transcript)] }}"),
    condition('result_ready', 'Result ready?', [660, 0], '={{ $json.event.status }}', 'completed'),
    code('saved', 'Return saved result', [880, -200], 'return [{json: $input.first().json.event.result}];'),
    condition('claim_ready', 'Claim acquired?', [880, 100], '={{ $json.event.status }}', 'claimed'),
    {'id': 'wait', 'name': 'Wait for processing', 'type': 'n8n-nodes-base.wait', 'typeVersion': 1.1,
     'position': [1100, 320], 'parameters': {'resume': 'timeInterval', 'amount': 2, 'unit': 'seconds'}},
    code('capture_claim', 'Capture processing claim', [1100, 100], 'return $input.all();'),
    condition('resolution_ready', 'Resolution saved?', [1320, 100], '={{ String($json.event.resolved) }}', 'true'),
    code('extract_input', 'Prepare extraction input', [1540, 100],
         "const t = $('Capture configuration').first().json.transcript; return [{json: {meeting_id: t.meeting_id, part_id: t.part_id}}];"),
    call('extract', 'Extract commitments', [1760, 100], 'PostMeetingExtraction'),
    code('resolution_input', 'Prepare resolution input', [1980, 100],
         "return [{json: {...$input.first().json, assignable_users: $('Capture configuration').first().json.assignable_users}}];"),
    call('resolve', 'Resolve candidates', [2200, 100], 'PostMeetingResolution'),
    pg('save', 'Store resolution', [2420, 100],
       'SELECT meeting_app.store_event_resolution($1, $2, $3::uuid, $4::jsonb, $5::jsonb) AS actions',
       "={{ [$json.meeting.meeting_id, $json.meeting.part_id, $('Capture processing claim').first().json.event.token, JSON.stringify($json.actions), JSON.stringify($json.meeting.decisions)] }}"),
    code('delivery_input', 'Prepare delivery input', [2640, 0],
         "const c = $('Capture configuration').first().json; const token = $('Capture processing claim').first().json.event.token; return [{json: {meeting_id: c.transcript.meeting_id, part_id: c.transcript.part_id, claim_token: token, team_id: c.team_id, channel_id: c.channel_id, assignable_users: c.assignable_users}}];"),
    call('delivery', 'Reconcile delivery', [2860, 0], 'PostMeetingDeliveryHandoff'),
    code('result', 'Return processing result', [3080, 0], 'return [{json: $input.first().json.delivery}];'),
]
pipeline = {'id': 'PostMeetingPipeline', 'name': 'Post-meeting · Process normalized transcript', 'active': False,
            'settings': {'executionOrder': 'v1', 'executionTimeout': 300,
                         'saveDataSuccessExecution': 'none', 'saveDataErrorExecution': 'none',
                         'saveManualExecutions': False}, 'nodes': pipeline_nodes, 'connections': {}}
pipeline_routes = {
    'Receive normalized transcript': ['Capture configuration'],
    'Capture configuration': ['Store transcript'],
    'Store transcript': ['Result ready?'],
    'Result ready?': ['Return saved result', 'Claim acquired?'],
    'Claim acquired?': ['Capture processing claim', 'Wait for processing'],
    'Wait for processing': ['Store transcript'],
    'Capture processing claim': ['Resolution saved?'],
    'Resolution saved?': ['Prepare delivery input', 'Prepare extraction input'],
    'Prepare extraction input': ['Extract commitments'],
    'Extract commitments': ['Prepare resolution input'],
    'Prepare resolution input': ['Resolve candidates'],
    'Resolve candidates': ['Store resolution'],
    'Store resolution': ['Prepare delivery input'],
    'Prepare delivery input': ['Reconcile delivery'],
    'Reconcile delivery': ['Return processing result'],
}
for source, targets in pipeline_routes.items():
    pipeline['connections'][source] = {'main': [[{'node': target, 'type': 'main', 'index': 0}] for target in targets]}

recording_nodes = [
    {'id': 'receive', 'name': 'Receive recording', 'type': 'n8n-nodes-base.executeWorkflowTrigger',
     'typeVersion': 1.1, 'position': [0, 0], 'parameters': {'inputSource': 'passthrough'}},
    code('capture', 'Capture trusted configuration', [220, 0],
         "const c = $input.first().json; if (!c.recording || !c.team_id || !c.channel_id || !c.assignable_users) throw new Error('Recording and trusted delivery configuration are required'); return [{json: c}];"),
    {'id': 'transcribe', 'name': 'Transcribe recording', 'type': 'n8n-nodes-base.httpRequest',
     'typeVersion': 4.2, 'position': [440, 0],
     'parameters': {'method': 'POST', 'url': 'http://intake:8080/recording', 'sendBody': True,
                    'contentType': 'json', 'specifyBody': 'json', 'jsonBody': '={{ JSON.stringify($json.recording) }}',
                    'options': {'timeout': 600000}}},
    code('prepare', 'Prepare transcript and destination', [660, 0],
         "const c = $('Capture trusted configuration').first().json; return [{json: {transcript: $input.first().json, team_id: c.team_id, channel_id: c.channel_id, assignable_users: c.assignable_users}}];"),
    call('pipeline', 'Process transcript', [880, 0], 'PostMeetingPipeline'),
]
recording_pipeline = {'id': 'PostMeetingRecordingPipeline', 'name': 'Post-meeting · Process recording', 'active': False,
                      'settings': {'executionOrder': 'v1', 'saveDataSuccessExecution': 'none', 'saveDataErrorExecution': 'none',
                                   'saveManualExecutions': False}, 'nodes': recording_nodes, 'connections': {}}
for source, target in zip(recording_nodes, recording_nodes[1:]):
    recording_pipeline['connections'][source['name']] = {'main': [[{'node': target['name'], 'type': 'main', 'index': 0}]]}

form_node, prepare_tracks = json.loads((ROOT / 'n8n/integration-form-template.json').read_text(encoding='utf-8'))
form_node['webhookId'] = 'post-meeting-integrated-recording'
form_node['parameters']['formTitle'] = 'Post-meeting recording and follow-up'
form_nodes = [form_node, prepare_tracks,
    pg('config', 'Load delivery configuration', [480, 0],
       'SELECT meeting_app.integration_config() AS config', '={{ [] }}'),
    code('combine', 'Prepare recording and destination', [720, 0],
         "const c = $input.first().json.config; return [{json: {recording: $('Prepare tracks').first().json, team_id: c.team_id, channel_id: c.channel_id, assignable_users: c.assignable_users}}];"),
    call('pipeline', 'Process recording', [960, 0], 'PostMeetingRecordingPipeline'),
]
integrated_form = {'id': 'PostMeetingIntegratedRecordingForm', 'name': 'Post-meeting · Recording and follow-up',
                   'active': False, 'settings': {'executionOrder': 'v1', 'saveDataSuccessExecution': 'none',
                   'saveDataErrorExecution': 'none', 'saveManualExecutions': False}, 'nodes': form_nodes, 'connections': {}}
for source, target in zip(form_nodes, form_nodes[1:]):
    integrated_form['connections'][source['name']] = {'main': [[{'node': target['name'], 'type': 'main', 'index': 0}]]}

outputs = {OUTPUT: workflow, ROOT / 'n8n/workflows/meeting-pipeline.json': pipeline,
           ROOT / 'n8n/workflows/recording-pipeline.json': recording_pipeline,
           ROOT / 'n8n/workflows/integrated-recording-form.json': integrated_form}
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--check', action='store_true')
check = parser.parse_args().check
for path, item in outputs.items():
    serialized = json.dumps(item, ensure_ascii=False, indent=2) + '\n'
    if check:
        if not path.exists() or path.read_text(encoding='utf-8') != serialized:
            sys.exit(f'{path.name} is stale. Run make workflow.')
    else:
        path.write_text(serialized, encoding='utf-8')
