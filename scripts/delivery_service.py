"""Run the all-meeting delivery cycle inside the Compose network."""
import os
import subprocess
import sys


def direct_query(sql, *psql_options):
    env = dict(os.environ, PGPASSWORD=os.environ['WORKFLOW_DB_PASSWORD'])
    result = subprocess.run(['psql', '-h', 'postgres', '-U', 'meeting_writer', '-d', 'meetings',
                             '-XqAt', '-v', 'ON_ERROR_STOP=1', *psql_options],
                            input=sql, text=True, encoding='utf-8', stdout=subprocess.PIPE,
                            env=env, check=True)
    return result.stdout.strip()


def main():
    # Both delivery workers import this adapter lazily; the cycle imports it
    # when loaded. Install the network adapter before importing the cycle.
    import replay
    replay.query = direct_query
    import delivery_cycle
    sys.argv = [sys.argv[0], '--all', '--watch']
    delivery_cycle.main()


if __name__ == '__main__':
    main()
