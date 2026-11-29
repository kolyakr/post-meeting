# Agent guide for post-meeting

## Project and current state

This project turns meeting commitments into assigned work. The planned flow is
Zoom or a local WebVTT fixture → n8n intake → Groq extraction → owner and
deadline resolution → chair review when needed → Linear issues and one Slack
recap. PostgreSQL stores the evidence and delivery state. Grafana reads
workflow data for monitoring.

The current baseline is a local replay of a fictional Ukrainian accounting
meeting with fixed extraction results. Both the CLI and the manual n8n workflow
call the same PostgreSQL function and return a JSON preview. Live intake, model
extraction, chair review, and remote publishing are staged in the issue backlog.
Check the linked issue before treating a planned integration as available.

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

For a machine without a local container runtime, open this repository on GitHub,
select **Code → Codespaces → Create codespace**, and open it in the browser or
VS Code. The repository's dev container installs Docker in the remote environment
and starts the stack and checks during creation. Use the Ports tab to open the
private n8n (15678) and Grafana (13000) forwarded URLs. In the Codespace terminal,
use the same `make` commands below. Codespaces availability, included usage and
billing depend on the GitHub account or organization. Stop the Codespace when
finished; preserve its `.env` alongside its volumes. This route still needs an
end-to-end Codespaces verification, including both web interfaces.

Use Python 3.9+, Make, and Docker Compose with a running Docker-compatible
runtime. On macOS use OrbStack or Docker Desktop; on Windows use Docker Desktop
with WSL 2 and run commands inside WSL. Run commands from the repository root.
Docker commands use the active context; select the intended local context before
starting the stack.

On Windows, install WSL 2 and Docker Desktop, enable its WSL 2 engine and
integration for the Linux distribution, and run all commands in a WSL terminal.
Install Python 3, Make, and Git there (on Ubuntu: `sudo apt update && sudo apt
install -y python3 make git`). Clone the repository into the Linux filesystem,
for example under `~/projects`. On macOS, open OrbStack or Docker Desktop and
complete its setup. Before `make up`, confirm `python3 --version`, `make
--version`, `docker compose version`, and `docker info` work. Check `docker
context show` and use `docker context use <name>` if the intended runtime is not
selected. Run `python3 -m unittest discover -s tests -v` for the Docker context
regression checks.

| Command | Purpose |
| --- | --- |
| `make up` | Generate local credentials if needed, start the stack, apply SQL, and import the n8n workflow |
| `make replay` | Print the reference meeting's JSON preview |
| `make check` | Check that the workflow export is current, replay twice, and verify preview content and database counts |
| `make workflow` | Regenerate the importable n8n JSON after changing its builder or fixture |
| `make migrate` | Apply the schema and grants to the running project database |
| `make import` | Import the exported workflow and its local database credential into the running n8n instance |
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
  access. Ensure any new migration is wired into the existing migration command.
- `n8n/build_workflow.py` builds the reference export in `n8n/workflows/`.
  Keep a builder and its regenerated workflow export together in the same change.
  `n8n/import.sh` is the current import entry point.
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
test logs, and sandbox runs.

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
   generated documents local. `AGENTS.md` is the shared Markdown exception.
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
