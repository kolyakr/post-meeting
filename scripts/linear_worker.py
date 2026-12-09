"""Deliver approved actions from the durable queue to Linear (issue #12).

The queue and its rules live in db/migrations/004_linear_delivery.sql. This
worker claims one delivery at a time, looks up its reserved issue UUID when an
earlier create may have reached Linear, and only creates the issue again after
Linear confirms that the UUID does not exist.

    python3 scripts/linear_worker.py --worker laptop-1 [--meeting ID] [--once]

LINEAR_API_KEY is read from the environment or the local .env file.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixture import ROOT  # noqa: E402

LINEAR_API = "https://api.linear.app/graphql"
FIND_ISSUE = "query($id: String!) { issue(id: $id) { id identifier url } }"
CREATE_ISSUE = (
    "mutation($input: IssueCreateInput!) {"
    " issueCreate(input: $input) { success issue { id identifier url } } }"
)


class LinearError(Exception):
    """Base class for Linear API failures."""


class LinearRejected(LinearError):
    """Linear definitely refused the request; retrying will not help."""


class LinearTimeout(LinearError):
    """The request may or may not have reached Linear."""


class LinearUnavailable(LinearError):
    """Linear could not answer, so the result is unknown."""


def _messages(errors):
    return "; ".join(e.get("extensions", {}).get("userPresentableMessage") or e.get("message", "")
                     for e in errors)


class LinearClient:
    """Minimal Linear GraphQL client that classifies every outcome.

    transport(payload_bytes) -> (http_status, body_bytes); network failures raise.
    """

    def __init__(self, api_key, transport=None, timeout=15):
        self.api_key = api_key
        self.timeout = timeout
        self.transport = transport or self._urllib

    def _urllib(self, payload):
        request = urllib.request.Request(
            LINEAR_API, data=payload, method="POST",
            headers={"Content-Type": "application/json", "Authorization": self.api_key})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def _post(self, query, variables):
        payload = json.dumps({"query": query, "variables": variables}).encode()
        status, body = self.transport(payload)
        try:
            return status, json.loads(body or b"{}")
        except ValueError:
            return status, {}

    def find_issue(self, issue_id):
        """Return {identifier, url}, None when Linear confirms absence, or raise LinearUnavailable."""
        try:
            status, body = self._post(FIND_ISSUE, {"id": issue_id})
        except OSError as error:
            raise LinearUnavailable(f"lookup failed: {error}") from error
        errors = body.get("errors") or []
        if status == 200 and not errors and (body.get("data") or {}).get("issue"):
            issue = body["data"]["issue"]
            return {"identifier": issue["identifier"], "url": issue["url"]}
        if status == 200 and errors and all(
                e.get("message", "").startswith("Entity not found") for e in errors):
            return None
        raise LinearUnavailable(f"lookup HTTP {status}: {_messages(errors) or 'no answer'}")

    def create_issue(self, issue):
        """Create the issue with its reserved id. Raise LinearRejected or LinearTimeout on failure."""
        try:
            status, body = self._post(CREATE_ISSUE, {"input": issue})
        except OSError as error:
            raise LinearTimeout(f"create failed: {error}") from error
        errors = body.get("errors") or []
        result = (body.get("data") or {}).get("issueCreate") or {}
        if status == 200 and not errors and result.get("success") and result.get("issue"):
            return {"identifier": result["issue"]["identifier"], "url": result["issue"]["url"]}
        invalid = errors and all(e.get("extensions", {}).get("type") == "invalid input" for e in errors)
        if status in (400, 401, 403) or (status == 200 and invalid):
            raise LinearRejected(f"create HTTP {status}: {_messages(errors) or 'rejected'}")
        raise LinearTimeout(f"create HTTP {status}: {_messages(errors) or 'outcome unknown'}")


def _timed_quote(cue, prefix=""):
    hours, seconds = divmod(cue["start_ms"] // 1000, 3600)
    minutes, seconds = divmod(seconds, 60)
    timestamp = f"{minutes:02}:{seconds:02}"
    if hours:
        timestamp = f"{hours}:{timestamp}"
    quote = "\n".join(f"> {line}" for line in cue["quote"].splitlines())
    return f"**{prefix}{timestamp}**\n{quote}"


def issue_input(claim, evidence=()):
    """Build IssueCreateInput from a claimed delivery, keeping the source evidence."""
    description = [_timed_quote(claim, "Source · ")]
    additional_quotes = [
        _timed_quote(cue) for cue in evidence
        if (cue["start_ms"], cue["quote"]) != (claim["start_ms"], claim["quote"])
    ]
    if additional_quotes:
        description.extend(["**Supporting quotes**", *additional_quotes])
    description.append(f'Transcript `{claim["meeting_id"]}/{claim["part_id"]}`')
    issue = {
        "id": claim["issue_uuid"],
        "teamId": claim["team_id"],
        "assigneeId": claim["assignee_id"],
        "title": claim["title"],
        "description": "\n\n".join(description),
    }
    if claim.get("due_on"):
        issue["dueDate"] = claim["due_on"]
    return issue


def _default_db(sql, *options):
    from replay import query
    return query(sql, *options)


class Queue:
    """Calls the queue functions in PostgreSQL."""

    def __init__(self, db, worker_id):
        self.db, self.worker = db, worker_id

    def _call(self, sql, **variables):
        options = ["-v", f"w={self.worker}"]
        for name, value in variables.items():
            options += ["-v", f"{name}={'' if value is None else value}"]
        return self.db(sql, *options)

    def claim(self, meeting_id, lease_seconds):
        row = self._call("SELECT meeting_app.claim_linear_delivery(:'w', :'s'::int, NULLIF(:'m', ''));",
                         s=lease_seconds, m=meeting_id)
        return json.loads(row) if row else None

    def begin_create(self, issue_uuid):
        return self._call("SELECT meeting_app.begin_linear_create(:'u'::uuid, :'w');", u=issue_uuid) == "t"

    def record(self, issue_uuid, result, issue=None, detail=None):
        issue = issue or {}
        return self._call(
            "SELECT meeting_app.record_linear_result(:'u'::uuid, :'w', :'r', "
            "NULLIF(:'i', ''), NULLIF(:'l', ''), NULLIF(:'d', ''));",
            u=issue_uuid, r=result, i=issue.get("identifier"), l=issue.get("url"),
            d=None if detail is None else " ".join(str(detail).split()))


def run_once(client, worker_id, meeting_id=None, lease_seconds=30, db=None, *, load_evidence=None):
    """Process at most one delivery. Returns None when nothing was claimable."""
    queue = Queue(db or _default_db, worker_id)
    claim = queue.claim(meeting_id, lease_seconds)
    if claim is None:
        return None
    reserved = claim["issue_uuid"]

    def done(status, issue=None):
        return {"issue_uuid": reserved, "action_id": claim["action_id"], "status": status,
                "url": (issue or {}).get("url")}

    if claim["needs_lookup"]:
        try:
            found = client.find_issue(reserved)
        except LinearError as error:
            return done(queue.record(reserved, "inaccessible", detail=error))
        if found:
            return done(queue.record(reserved, "found", found), found)
        queue.record(reserved, "absent")

    if not queue.begin_create(reserved):
        return done("failed")
    try:
        evidence = load_evidence(reserved) if load_evidence else ()
        created = client.create_issue(issue_input(claim, evidence))
    except LinearRejected as error:
        # A worker whose lease expired may have created this UUID meanwhile,
        # and Linear refuses a second create with the same id.
        try:
            found = client.find_issue(reserved)
        except LinearError:
            found = None
        if found:
            return done(queue.record(reserved, "found", found), found)
        return done(queue.record(reserved, "rejected", detail=error))
    except LinearError as error:
        return done(queue.record(reserved, "timeout", detail=error))
    return done(queue.record(reserved, "created", created), created)


def _api_key():
    if os.environ.get("LINEAR_API_KEY"):
        return os.environ["LINEAR_API_KEY"]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("LINEAR_API_KEY="):
                return line.split("=", 1)[1].strip()
    return ""


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--worker", default=f"worker-{os.getpid()}")
    parser.add_argument("--meeting", help="only deliver actions of this meeting")
    parser.add_argument("--lease", type=int, default=60, help="claim lease in seconds")
    parser.add_argument("--once", action="store_true", help="process at most one delivery")
    args = parser.parse_args()
    key = _api_key()
    if not key.startswith("lin_api_"):
        raise SystemExit("Set LINEAR_API_KEY to a Linear personal API key (lin_api_...).")
    client = LinearClient(key)
    while True:
        result = run_once(client, args.worker, args.meeting, args.lease)
        if result is None:
            break
        print(json.dumps(result, ensure_ascii=False))
        # An uncertain delivery is claimable again at once; leave it for the next run.
        if args.once or result["status"] == "uncertain":
            break


if __name__ == "__main__":
    main()
