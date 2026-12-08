"""Reconcile and deliver one meeting using the existing durable workers.

Run explicitly for a trusted configuration JSON containing team_id, channel_id,
and an assignable_users object mapping local roster IDs to Linear user IDs:

    python3 scripts/delivery_cycle.py --meeting MEETING_ID --config CONFIG.json

Use --watch to repeat at a bounded interval, including after a chair decision.
To process all meetings registered for the operator-configured destination:

    python3 scripts/delivery_cycle.py --all --watch

Provider credentials are read from the environment or local .env by the workers.
"""
import argparse
import json
import os
from pathlib import Path
import time

import linear_worker
import slack_worker
from replay import query


def _sync(meeting_id, config):
    return json.loads(query(
        "SELECT meeting_app.sync_delivery(:'m', :'team', :'channel', :'users'::jsonb);",
        '-v', f'm={meeting_id}', '-v', f"team={config['team_id']}",
        '-v', f"channel={config['channel_id']}", '-v',
        'users=' + json.dumps(config['assignable_users'], ensure_ascii=False)))


class EvidenceLinearClient:
    """Attach database-reconstructed supporting cues before an issue create."""
    def __init__(self, client):
        self.client = client

    def find_issue(self, issue_id):
        return self.client.find_issue(issue_id)

    def create_issue(self, issue):
        evidence = json.loads(query("SELECT meeting_app.delivery_evidence(:'issue'::uuid);",
                                    '-v', 'issue=' + issue['id']))
        issue = dict(issue)
        if evidence:
            issue['description'] += '\n\nSupporting source cues:'
            for cue in evidence:
                issue['description'] += f"\n- {cue['cue_id']} at {cue['start_ms']} ms: {cue['quote']}"
        return self.client.create_issue(issue)


def run_cycle(meeting_id, config, linear_client, slack_client, worker_id, max_actions=100, sync=_sync):
    """Reconcile, deliver a bounded batch, refresh confirmed links, and post once.

    An uncertain result ends the Linear batch; the next cycle reconciles it
    before retrying. Both workers retain their own durable lease and retry rules.
    """
    if not isinstance(meeting_id, str) or not meeting_id.strip() or not isinstance(config, dict):
        raise ValueError('Meeting and delivery configuration are required')
    if any(not isinstance(config.get(k), str) or not config[k].strip() for k in ('team_id', 'channel_id')):
        raise ValueError('Team and channel are required')
    if not isinstance(config.get('assignable_users'), dict) or not isinstance(max_actions, int) or max_actions < 1:
        raise ValueError('User mapping and a positive batch limit are required')
    sync(meeting_id, config)
    deliveries = []
    for _ in range(max_actions):
        outcome = linear_worker.run_once(EvidenceLinearClient(linear_client), worker_id, meeting_id=meeting_id, lease_seconds=60)
        if outcome is None:
            break
        deliveries.append(outcome)
        if outcome['status'] not in ('delivered', 'failed'):
            break
    recap = sync(meeting_id, config)
    slack = (slack_worker.run_once(slack_client, worker_id, meeting_id=meeting_id, lease_seconds=60)
             if recap['awaiting_delivery'] == 0 else None)
    return {'meeting_id': meeting_id, 'linear': deliveries, 'recap': recap, 'slack': slack}


def active_meetings(config):
    return json.loads(query("SELECT meeting_app.active_delivery_meetings(:'team', :'channel');",
                            '-v', 'team=' + config['team_id'], '-v', 'channel=' + config['channel_id']))


def run_all_cycles(config, linear_client, slack_client, worker_id, meetings=active_meetings, cycle=run_cycle):
    results = []
    for meeting_id in meetings(config):
        try:
            results.append(cycle(meeting_id, config, linear_client, slack_client, worker_id))
        except Exception as error:
            # Avoid leaking provider messages or credentials into worker logs.
            results.append({'meeting_id': meeting_id, 'error': type(error).__name__})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--meeting')
    selection.add_argument('--all', action='store_true', help='all meetings for the operator-configured destination')
    parser.add_argument('--config', help='path to trusted JSON delivery configuration (required with --meeting)')
    parser.add_argument('--watch', action='store_true', help='repeat until interrupted')
    parser.add_argument('--interval', type=int, default=30, help='seconds between cycles (minimum 30)')
    args = parser.parse_args()
    if args.interval < 30:
        parser.error('--interval must be at least 30 seconds')
    if args.all and args.config:
        parser.error('--all reads operator configuration from the database')
    if args.meeting and not args.config:
        parser.error('--meeting requires --config')
    if args.meeting:
        with Path(args.config).open(encoding='utf-8') as source:
            config = json.load(source)
    linear_key, slack_token = linear_worker._api_key(), slack_worker._token()
    if not linear_key.startswith('lin_api_') or not slack_token.startswith('xoxb-'):
        raise SystemExit('Configure both Linear and Slack provider credentials before running delivery.')
    linear = linear_worker.LinearClient(linear_key)
    slack = slack_worker.SlackClient(slack_token)
    worker_id = f'integration-{os.getpid()}'
    while True:
        if args.all:
            config = json.loads(query('SELECT meeting_app.integration_config();'))
            result = run_all_cycles(config, linear, slack, worker_id)
        else:
            result = run_cycle(args.meeting, config, linear, slack, worker_id)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if not args.watch:
            break
        time.sleep(args.interval)


if __name__ == '__main__':
    main()
