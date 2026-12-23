# Agent guide for post-meeting

## Project and current state

This project turns meeting commitments into assigned work:

1. A recording posted in Slack, or tracks uploaded through the n8n form, enters n8n.
2. Groq Whisper transcribes it. The intake service names the speaker of each phrase
   from the track or from a consented voice sample in `voices/`. A phrase without a
   clear match stays `unknown`.
3. Groq extracts commitments and decisions. A long transcript is sent in parts.
4. The resolution service finds the owner and due date. Unclear items wait for the
   chair, called "тімлід" in user-facing text.
5. The delivery worker creates Linear issues and one Slack recap per meeting.

PostgreSQL stores the evidence and delivery state. Grafana reads it for monitoring.
Every input produces the same v1 named-speaker WebVTT, so later stages never depend
on the source. Milestones 1 to 4 are complete. `README.md` explains the setup in
Ukrainian. The local replay of a fictional accounting meeting needs no provider keys
and remains the quickest check of the database and n8n.

## Work from GitHub issues

Use [GitHub Issues](https://github.com/kolyakr/post-meeting/issues) for development
work and Linear for the meeting follow-up issues created by the product. Read the
full issue, including its expected outputs, ownership, scope, acceptance checks,
verification commands, and GitHub blocking relationships. Coordinate changes to
shared contracts with the affected milestone owners. Use fixtures to work on
independent components while a live integration is pending.

| Milestone | Owner | Scope |
| --- | --- | --- |
| [M1](https://github.com/kolyakr/post-meeting/milestone/1) | FlyingYura | Shared fixture, local replay, and sandbox access |
| [M2](https://github.com/kolyakr/post-meeting/milestone/2) | kolyakr | Intake, extraction, resolution, chair review, and integration |
| [M3](https://github.com/kolyakr/post-meeting/milestone/3) | nimpo0 | Delivery, deduplication, retries, and recovery |
| [M4](https://github.com/kolyakr/post-meeting/milestone/4) | arocasim | Labeled fixtures, evaluation, and demo rehearsal |

## Run and verify locally

Use Python 3.9+, Make, and Docker Compose. Run commands from the repository root.
They use the active Docker context, so check `docker context show` first.

| Command | Purpose |
| --- | --- |
| `make up` | Generate local credentials if needed, start the stack, apply SQL, and import the workflows |
| `make check` | Check that every workflow export is current, replay twice, and verify preview content and database counts |
| `make test` | Run all tests; database tests need the running stack, voice tests need numpy |
| `make replay` | Print the reference meeting's JSON preview |
| `make workflow` | Regenerate the importable n8n JSON after changing a builder or fixture |
| `make migrate` | Apply the schema and grants to the running project database |
| `make import` | Import the workflows and their local credentials into n8n; this unpublishes them |
| `make publish` | Publish the workflows and restart n8n and the intake service |
| `make configure` | Store the Linear and Slack destinations from the local `config.json` |
| `make review-chair` | Let the n8n owner, or `REVIEW_CHAIR_ID`, decide unclear commitments |
| `make delivery-start`, `make delivery-stop` | Start or stop publishing to Linear and Slack |
| `make down` | Stop the stack while retaining its named volumes |

n8n is at `http://localhost:15678`. Open **Post-meeting · Reference replay** to
run the local workflow in the editor. Grafana is at `http://localhost:13000`.
Its **Meetings** data source uses a read-only database login. PostgreSQL stays
inside the Compose network. Keep the generated `.env` with its local volumes
because its n8n encryption key is needed to read stored credentials.

## Code and data contracts

- `fixtures/onboarding/meeting.vtt` provides numbered speaker cues.
  `meeting.json` holds the local meeting metadata, synthetic roster, and fixed
  extraction. `expected.json` independently specifies the preview.
- `scripts/fixture.py` builds the reference payload. `scripts/replay.py`
  calls `meeting_app.replay_fixture(jsonb)` and verifies the expected output.
- `db/migrations/` owns schema and replay logic. `db/access.sql` owns database
  access. `make migrate` applies every file in name order on each run, so keep
  migrations repeatable.
- `n8n/build_*.py` builds the exports in `n8n/workflows/`. Keep a builder and its
  regenerated export together in the same change. `n8n/import.sh` imports them and
  `n8n/publish.sh` publishes them.
- `delivery-sandbox.json` and `recording-intake.json` check one stage at a time.
  `make publish` leaves them unpublished.
- `grafana/provisioning/` holds the local Grafana configuration.

The v1 payload includes the meeting ID, transcript part ID, start time with UTC
offset, IANA timezone, roster, cues, actions, and decisions. Cue IDs and action
IDs are scoped to the meeting and transcript part. Cues retain speaker, text,
and millisecond offsets. Preserve original owner and deadline wording. Use JSON
`null` for unresolved owners and absent dates. Fixture roster IDs are local
identifiers and must be mapped to real Linear users by the delivery setup.

The reference run has four cues, two action candidates, and one decision. Olena's
approved action has a due date of 27 November 2026 and a quote from 04:12. The
balance-reconciliation action needs an owner. Repeating the same meeting and
part returns the same action IDs and preview. Changing content under those same
IDs reports a conflict.

For live integration work, verify evidence against stored cues before publishing.
Resolve the assignee through the roster and the due date in the meeting's time
zone. Route ambiguous items to private chair review. Use one reserved Linear
issue UUID per approved action and one Slack recap per meeting. When a create
request may have succeeded, reconcile it before retrying. Keep provider
credentials in local configuration and use synthetic data in fixtures, issues,
test logs, and sandbox runs. Record only teammates who agree to it, reading
synthetic scripts. Keep audio out of the repository. Commit the saved Whisper
JSON responses as test fixtures instead, so intake tests make no network calls.

## Branches, commits, and pull requests

1. Check `git status --short --branch` and preserve any existing work. Start a
   branch from current `origin/main` for each issue. Use
   `issue/<number>-<short-slug>`, for example
   `issue/8-owner-and-date-resolution`. Use `chore/<short-slug>` for maintenance
   without an issue. Reuse the issue branch if it already exists.
2. Keep each change scoped to its issue. Stage the intended paths and inspect
   `git diff --cached` and `git diff --cached --check` before committing. Use
   a message that states the change, for example
   `Resolve action owners and deadlines (#8)`.
3. Push the working branch with `git push -u origin HEAD` and open a pull request
   into `main` for development changes. Include the issue link, what changed,
   verification commands and results, and any remaining required checks. Use
   `Refs #8` for partial work so merging it leaves the issue open.
4. Commit source code, runtime configuration, synthetic fixtures, and required
   workflow exports. Keep personal notes, reports, diagrams, screenshots, and
   generated documents local. `README.md` and `AGENTS.md` are the shared Markdown
   exceptions.
   Keep `.env` and credentials out of commits.

These commands start issue 8 from the current default branch.

~~~sh
gh issue view 8 --repo kolyakr/post-meeting
git fetch origin
git switch --no-track -c issue/8-owner-and-date-resolution origin/main
~~~

## Test first and close only when complete

Write a focused test or repeatable workflow check for each behavior change.
Confirm it fails for the expected reason before implementation. Make the
smallest change that passes, then refactor and rerun the relevant checks. Cover
the success case and the failure cases named in the issue. For verification-only
work, write down the scenario and expected result before running the check.

An issue is complete once every required outcome, scope constraint, rule, and
acceptance check in the issue is satisfied and all its blockers are complete.
Record the verification commands and results or link sanitized evidence in the
issue. Use a fallback or simulated result only where the issue allows it for
that specific check. Keep the issue open while any requirement is outstanding.
