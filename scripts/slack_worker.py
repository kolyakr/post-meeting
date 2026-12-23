"""Post and update one Slack recap per meeting from the durable queue (issue #13).

The queue and its rules live in db/migrations/005_slack_delivery.sql. This
worker claims one meeting's recap at a time, posts it once with a stable
meeting reference in the message metadata, and afterwards edits the same
message. When the outcome of a first post is unknown it searches the channel
for that reference and only posts again after Slack confirms it is absent.
The worker only reads the issue links it is given and never calls Linear.

    python3 scripts/slack_worker.py --worker laptop-1 [--meeting ID] [--once]

SLACK_BOT_TOKEN is read from the environment or the local .env file. Looking
up an uncertain first post needs the channel history scope
(groups:history for a private channel) in addition to chat:write.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixture import ROOT  # noqa: E402

SLACK_API = "https://slack.com/api/"
EVENT_TYPE = "post_meeting_recap"
HISTORY_PAGES = 20

# Errors after which Slack has certainly not written the message.
DEFINITE_ERRORS = {
    "not_in_channel", "channel_not_found", "is_archived", "invalid_auth", "not_authed",
    "account_inactive", "token_revoked", "missing_scope", "message_not_found",
    "cant_update_message", "edit_window_closed", "msg_too_long", "no_text",
    "invalid_metadata_format", "invalid_metadata_schema", "restricted_action",
}


class SlackError(Exception):
    """Base class for Slack API failures."""


class SlackRejected(SlackError):
    """Slack definitely refused the request; retrying will not help."""


class SlackTimeout(SlackError):
    """The request may or may not have reached Slack."""


class SlackUnavailable(SlackError):
    """Slack could not answer, so the result is unknown."""


class SlackClient:
    """Minimal Slack Web API client that classifies every outcome.

    transport(method, payload_dict) -> (http_status, body_bytes); network failures raise.
    """

    def __init__(self, token, transport=None, timeout=15):
        self.token = token
        self.timeout = timeout
        self.transport = transport or self._urllib

    def _urllib(self, method, payload):
        headers = {"Authorization": "Bearer " + self.token}
        if method.startswith("chat."):
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json; charset=utf-8"
        else:  # read methods take form-encoded arguments
            data = urllib.parse.urlencode(
                {k: str(v).lower() if isinstance(v, bool) else v for k, v in payload.items()}).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(SLACK_API + method, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def _call(self, method, payload):
        status, body = self.transport(method, payload)
        try:
            return status, json.loads(body or b"{}")
        except ValueError:
            return status, {}

    def _write(self, method, payload):
        try:
            status, body = self._call(method, payload)
        except OSError as error:
            raise SlackTimeout(f"{method} failed: {error}") from error
        if status == 200 and body.get("ok") and body.get("ts"):
            return body["ts"]
        error = body.get("error") or f"HTTP {status}"
        if status == 200 and error in DEFINITE_ERRORS:
            raise SlackRejected(error)
        raise SlackTimeout(f"{method}: {error}")

    def post_message(self, channel, text, meeting_id):
        return self._write("chat.postMessage", {
            "channel": channel, "text": text, "unfurl_links": False,
            "metadata": {"event_type": EVENT_TYPE, "event_payload": {"meeting_id": meeting_id}}})

    def update_message(self, channel, ts, text):
        return self._write("chat.update", {"channel": channel, "ts": ts, "text": text})

    def find_recap(self, channel, meeting_id):
        """Return the ts of the meeting's recap, None when it is confirmed absent, or raise."""
        cursor = None
        for _ in range(HISTORY_PAGES):
            payload = {"channel": channel, "limit": 200, "include_all_metadata": True}
            if cursor:
                payload["cursor"] = cursor
            try:
                status, body = self._call("conversations.history", payload)
            except OSError as error:
                raise SlackUnavailable(f"history lookup failed: {error}") from error
            if status != 200 or not body.get("ok"):
                raise SlackUnavailable(f"history lookup: {body.get('error') or f'HTTP {status}'}")
            for message in body.get("messages", []):
                metadata = message.get("metadata") or {}
                if (metadata.get("event_type") == EVENT_TYPE
                        and (metadata.get("event_payload") or {}).get("meeting_id") == meeting_id):
                    return message["ts"]
            cursor = (body.get("response_metadata") or {}).get("next_cursor")
            if not body.get("has_more") or not cursor:
                return None
        raise SlackUnavailable(f"history lookup: no answer within {HISTORY_PAGES} pages")


def escape(text):
    """Escape the characters Slack uses for links and mentions."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def recap_text(meeting_id, content):
    """Write the team's recap: who does what by when, then what was decided."""
    lines = ["*Підсумок міту*"]
    if content["links"]:
        lines += ["", "*Завдання*"]
    for link in content["links"]:
        owner = f"*{escape(link['owner'])}:* " if link.get("owner") else ""
        task = f"{escape(link['description'])} " if link.get("description") else ""
        due = " до " + ".".join(reversed(escape(link["due_on"]).split("-")[1:])) if link.get("due_on") else ""
        lines.append(f"• {owner}{task}<{escape(link['url'])}|{escape(link['identifier'])}>{due}")
    if content["decisions"]:
        lines += ["", "*Рішення*"]
    lines += [f"• {escape(decision)}" for decision in content["decisions"]]
    lines += ["", f"*Чекає на тімліда: {content['pending_reviews']}*", f"`{escape(meeting_id)}`"]
    return "\n".join(lines)


def _default_db(sql, *options):
    from replay import query
    return query(sql, *options)


class Queue:
    """Calls the recap queue functions in PostgreSQL."""

    def __init__(self, db, worker_id):
        self.db, self.worker = db, worker_id

    def _call(self, sql, **variables):
        options = ["-v", f"w={self.worker}"]
        for name, value in variables.items():
            options += ["-v", f"{name}={'' if value is None else value}"]
        return self.db(sql, *options)

    def claim(self, meeting_id, lease_seconds):
        row = self._call("SELECT meeting_app.claim_slack_recap(:'w', :'s'::int, NULLIF(:'m', ''));",
                         s=lease_seconds, m=meeting_id)
        return json.loads(row) if row else None

    def begin(self, meeting_id, revision):
        return self._call("SELECT meeting_app.begin_slack_post(:'m', :'w', :'r'::int);",
                          m=meeting_id, r=revision) == "t"

    def record(self, meeting_id, revision, result, ts=None, detail=None):
        return self._call(
            "SELECT meeting_app.record_slack_result(:'m', :'w', :'r'::int, :'o', "
            "NULLIF(:'t', ''), NULLIF(:'d', ''));",
            m=meeting_id, r=revision, o=result, t=ts,
            d=None if detail is None else " ".join(str(detail).split()))


def run_once(client, worker_id, meeting_id=None, lease_seconds=30, db=None):
    """Process at most one meeting's recap. Returns None when nothing was claimable."""
    queue = Queue(db or _default_db, worker_id)
    claim = queue.claim(meeting_id, lease_seconds)
    if claim is None:
        return None
    mid, revision, channel, ts = claim["meeting_id"], claim["revision"], claim["channel"], claim["ts"]

    def done(status, new_ts=None):
        return {"meeting_id": mid, "revision": revision, "status": status, "ts": new_ts or ts}

    if claim["needs_lookup"]:
        try:
            found = client.find_recap(channel, mid)
        except SlackError as error:
            return done(queue.record(mid, revision, "inaccessible", detail=error))
        if found:
            return done(queue.record(mid, revision, "found", ts=found), found)
        queue.record(mid, revision, "absent")

    if not queue.begin(mid, revision):
        return done("failed")
    text = recap_text(mid, claim["content"])
    try:
        if ts:
            new_ts, result = client.update_message(channel, ts, text), "updated"
        else:
            new_ts, result = client.post_message(channel, text, mid), "posted"
    except SlackRejected as error:
        return done(queue.record(mid, revision, "rejected", detail=error))
    except SlackError as error:
        return done(queue.record(mid, revision, "timeout", detail=error))
    return done(queue.record(mid, revision, result, ts=new_ts), new_ts)


def _token():
    if os.environ.get("SLACK_BOT_TOKEN"):
        return os.environ["SLACK_BOT_TOKEN"]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("SLACK_BOT_TOKEN="):
                return line.split("=", 1)[1].strip()
    return ""


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--worker", default=f"worker-{os.getpid()}")
    parser.add_argument("--meeting", help="only process the recap of this meeting")
    parser.add_argument("--lease", type=int, default=60, help="claim lease in seconds")
    parser.add_argument("--once", action="store_true", help="process at most one recap")
    args = parser.parse_args()
    token = _token()
    if not token.startswith("xoxb-"):
        raise SystemExit("Set SLACK_BOT_TOKEN to a Slack bot token (xoxb-...).")
    client = SlackClient(token)
    while True:
        result = run_once(client, args.worker, args.meeting, args.lease)
        if result is None:
            break
        print(json.dumps(result, ensure_ascii=False))
        # An uncertain recap is claimable again at once; leave it for the next run.
        if args.once or result["status"] in ("uncertain", "stale"):
            break


if __name__ == "__main__":
    main()
