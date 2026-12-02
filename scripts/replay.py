"""Replay the reference fixture through the same Postgres function used by n8n."""
import argparse
import json
import subprocess
import sys

from fixture import reference_payload, SAMPLE, ROOT


def query(sql, *psql_options):
    result = subprocess.run(
        ["docker", "--context", "orbstack", "compose", "exec", "-T", "postgres", "sh", "-ec",
         'PGPASSWORD="$WORKFLOW_DB_PASSWORD" exec psql -h 127.0.0.1 -U meeting_writer -d meetings -XqAt -v ON_ERROR_STOP=1 "$@"',
         "psql", *psql_options],
        cwd=ROOT, input=sql, text=True, encoding="utf-8", stdout=subprocess.PIPE, check=True)
    return result.stdout.strip()


def replay(payload):
    result = query("SELECT meeting_app.replay_fixture(:'fixture'::jsonb);",
                   "-v", "fixture=" + json.dumps(payload, ensure_ascii=False))
    return json.loads(result)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    check = parser.parse_args().check
    payload = reference_payload()
    result = replay(payload)
    if check:
        expected = json.loads((SAMPLE / "expected.json").read_text(encoding="utf-8"))
        if result != expected or replay(payload) != expected:
            raise SystemExit("Replay output differs from expected.json")
        counts = query("""
            SELECT (SELECT count(*) FROM meeting_app.cues WHERE meeting_id=m AND part_id=p),
                   (SELECT count(*) FROM meeting_app.actions WHERE meeting_id=m AND part_id=p),
                   (SELECT count(*) FROM meeting_app.decisions WHERE meeting_id=m AND part_id=p)
            FROM (VALUES ('demo-onboarding-20261123', 'demo-vtt-01')) AS fixture(m,p);
        """)
        if counts != "4|2|1":
            raise SystemExit(f"Unexpected cue/action/decision counts: {counts}")
        print("Replay passed twice: 4 cues, 2 actions, 1 decision.")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
