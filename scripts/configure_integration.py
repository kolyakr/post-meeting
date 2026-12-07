"""Set operator-controlled destinations for the integrated recording form.

After verifying the team, channel, and Linear user mapping, run:
    python3 scripts/configure_integration.py --config /path/to/config.json

The JSON has team_id, channel_id, and assignable_users (an object mapping
fixture roster IDs to real Linear user IDs). This uses the local database
administrator, not the restricted workflow account. Keep the file local.
"""
import argparse
import json
from pathlib import Path
import subprocess

from fixture import ROOT


def validate(config):
    if not isinstance(config, dict) or set(config) != {'team_id', 'channel_id', 'assignable_users'}:
        raise ValueError('Expected team_id, channel_id, and assignable_users')
    if any(not isinstance(config[k], str) or not config[k].strip() for k in ('team_id', 'channel_id')):
        raise ValueError('Team and channel must be nonempty strings')
    users = config['assignable_users']
    if not isinstance(users, dict) or any(not isinstance(k, str) or not k.strip() or
                                          not isinstance(v, str) or not v.strip() for k, v in users.items()):
        raise ValueError('Assignable users must map nonempty local IDs to nonempty Linear IDs')
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, help='local JSON file with verified delivery destinations')
    args = parser.parse_args()
    try:
        config = validate(json.loads(Path(args.config).read_text(encoding='utf-8')))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    statement = """INSERT INTO meeting_app.integration_settings(singleton, config)
                   VALUES (true, :'config'::jsonb)
                   ON CONFLICT (singleton) DO UPDATE SET config = excluded.config;"""
    subprocess.run(['docker', '--context', 'orbstack', 'compose', 'exec', '-T', 'postgres',
                    'psql', '-Xq', '-v', 'ON_ERROR_STOP=1', '-v',
                    'config=' + json.dumps(config, ensure_ascii=False), '-U', 'postgres', '-d', 'meetings'],
                   cwd=ROOT, input=statement, text=True, check=True)
    print('Integration destinations configured.')


if __name__ == '__main__':
    main()
