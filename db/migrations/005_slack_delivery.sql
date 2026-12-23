-- One Slack recap per meeting, recovered independently of Linear (issue #13).
--
-- request_slack_recap stores the latest recap content (committed decisions,
-- confirmed issue links, pending review count) and bumps a revision number
-- whenever the content changes. A worker claims the meeting's recap under a
-- lease, posts it once and afterwards edits the same message (channel + ts).
--
-- Status flow:
--   queued -> in_flight -> posted (Slack shows the latest revision)
--                       -> queued    (a newer revision arrived meanwhile)
--                       -> uncertain (timeout or inaccessible lookup) -> in_flight ...
--                       -> failed    (rejected, or retry limit reached)
-- A first post with an unknown outcome is looked up by its meeting reference
-- before posting again. A worker that lost its claim cannot record success;
-- if it still wrote to Slack, the recap is queued so the latest revision is
-- written again.
BEGIN;
SET LOCAL search_path TO meeting_app;

CREATE TABLE IF NOT EXISTS slack_recaps (
    meeting_id text PRIMARY KEY REFERENCES meetings,
    channel text NOT NULL CHECK (channel <> ''),
    ts text,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'in_flight', 'uncertain', 'posted', 'failed')),
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    content jsonb NOT NULL,
    posted_revision integer,
    inflight_revision integer,
    needs_refresh boolean NOT NULL DEFAULT false,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
    claimed_by text,
    lease_until timestamptz,
    last_error text,
    requested_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (status <> 'posted' OR ts IS NOT NULL),
    CHECK (status <> 'in_flight' OR (claimed_by IS NOT NULL AND lease_until IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS slack_recap_attempts (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    meeting_id text NOT NULL REFERENCES slack_recaps,
    revision integer NOT NULL,
    attempt_no integer NOT NULL,
    worker_id text NOT NULL,
    outcome text NOT NULL CHECK (outcome IN
        ('posted', 'updated', 'found', 'absent', 'inaccessible', 'timeout', 'rejected', 'stale')),
    detail text,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Store the latest recap content for a meeting and return its revision.
-- Unchanged content keeps the revision, so nothing is posted again.
CREATE OR REPLACE FUNCTION request_slack_recap(
    mid text, chan text, links jsonb, pending_reviews integer, retry_limit integer DEFAULT 3
) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    r slack_recaps%ROWTYPE;
    body jsonb;
BEGIN
    IF jsonb_typeof(links) IS DISTINCT FROM 'array' OR pending_reviews IS NULL OR pending_reviews < 0 THEN
        RAISE EXCEPTION 'Recap needs a list of issue links and a non-negative review count';
    END IF;
    body := jsonb_build_object(
        'decisions', (SELECT coalesce(jsonb_agg(decision_text ORDER BY part_id, start_ms, cue_id, decision_text), '[]')
                      FROM decisions JOIN cues USING (meeting_id, part_id, cue_id) WHERE meeting_id = mid),
        'links', links,
        'pending_reviews', pending_reviews);

    SELECT * INTO r FROM slack_recaps WHERE meeting_id = mid FOR UPDATE;
    IF NOT FOUND THEN
        INSERT INTO slack_recaps (meeting_id, channel, content, max_attempts)
            VALUES (mid, chan, body, retry_limit);
        RETURN 1;
    END IF;
    IF r.channel <> chan THEN
        RAISE EXCEPTION 'Meeting % already has its recap in channel %', mid, r.channel;
    END IF;
    IF r.content = body THEN
        RETURN r.revision;
    END IF;

    UPDATE slack_recaps SET
        revision = revision + 1, content = body, max_attempts = retry_limit,
        -- A posted or failed recap starts a fresh attempt budget for the new content.
        status = CASE WHEN status IN ('posted', 'failed') THEN 'queued' ELSE status END,
        attempts = CASE WHEN status IN ('posted', 'failed') THEN 0 ELSE attempts END,
        requested_at = now(), updated_at = now()
    WHERE meeting_id = mid;
    RETURN r.revision + 1;
END;
$$;

-- Claim the recap of one meeting under a lease. SKIP LOCKED and the lease keep
-- two workers from writing the same recap, so its updates are serialized.
CREATE OR REPLACE FUNCTION claim_slack_recap(
    worker text, lease_seconds integer, only_meeting text DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    r slack_recaps%ROWTYPE;
BEGIN
    IF worker IS NULL OR worker = '' OR lease_seconds IS NULL OR lease_seconds <= 0 THEN
        RAISE EXCEPTION 'A worker name and a positive lease are required';
    END IF;
    SELECT * INTO r FROM slack_recaps
        WHERE (only_meeting IS NULL OR meeting_id = only_meeting)
          AND (status IN ('queued', 'uncertain')
               OR (status = 'in_flight' AND lease_until < now()))
        ORDER BY requested_at, meeting_id
        LIMIT 1 FOR UPDATE SKIP LOCKED;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    UPDATE slack_recaps
        SET status = 'in_flight', claimed_by = worker,
            lease_until = now() + make_interval(secs => lease_seconds), updated_at = now()
        WHERE meeting_id = r.meeting_id;
    RETURN jsonb_build_object(
        'meeting_id', r.meeting_id, 'channel', r.channel, 'ts', r.ts,
        'revision', r.revision, 'content', r.content,
        -- A first post may have reached Slack: find it before posting again.
        'needs_lookup', r.ts IS NULL AND r.attempts > 0);
END;
$$;

-- Count a post or update before calling Slack. Returns false and marks the
-- recap failed when the retry limit is already used up.
CREATE OR REPLACE FUNCTION begin_slack_post(mid text, worker text, rev integer) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    r slack_recaps%ROWTYPE;
BEGIN
    SELECT * INTO r FROM slack_recaps WHERE meeting_id = mid FOR UPDATE;
    IF NOT FOUND OR r.status <> 'in_flight' OR r.claimed_by IS DISTINCT FROM worker THEN
        RAISE EXCEPTION 'Worker % does not hold the recap of %', worker, mid;
    END IF;
    IF r.attempts >= r.max_attempts THEN
        UPDATE slack_recaps
            SET status = 'failed', claimed_by = NULL, lease_until = NULL, updated_at = now(),
                last_error = format('Retry limit of %s attempts reached', r.max_attempts)
            WHERE meeting_id = mid;
        RETURN false;
    END IF;
    UPDATE slack_recaps SET attempts = attempts + 1, inflight_revision = rev, updated_at = now()
        WHERE meeting_id = mid;
    RETURN true;
END;
$$;

-- Record what the worker observed for revision rev and return the new status.
-- 'absent' keeps the claim so the worker can post again.
CREATE OR REPLACE FUNCTION record_slack_result(
    mid text, worker text, rev integer, result text,
    new_ts text DEFAULT NULL, detail text DEFAULT NULL
) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    r slack_recaps%ROWTYPE;
    shown integer;
    next_status text;
BEGIN
    IF result NOT IN ('posted', 'updated', 'found', 'absent', 'inaccessible', 'timeout', 'rejected') THEN
        RAISE EXCEPTION 'Unknown Slack result %', result;
    END IF;
    SELECT * INTO r FROM slack_recaps WHERE meeting_id = mid FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'No recap for meeting %', mid;
    END IF;

    IF r.status <> 'in_flight' OR r.claimed_by IS DISTINCT FROM worker THEN
        -- This worker lost its claim. If it wrote to Slack anyway, the message
        -- may now show an older revision, so write the latest one again.
        INSERT INTO slack_recap_attempts (meeting_id, revision, attempt_no, worker_id, outcome, detail)
            VALUES (mid, rev, r.attempts, worker, 'stale',
                    format('%s without a claim%s', result, coalesce(': ' || detail, '')));
        IF result IN ('posted', 'updated') THEN
            UPDATE slack_recaps SET
                needs_refresh = needs_refresh OR status = 'in_flight',
                status = CASE WHEN status = 'posted' THEN 'queued' ELSE status END,
                updated_at = now()
            WHERE meeting_id = mid;
        END IF;
        RETURN 'stale';
    END IF;

    IF result IN ('posted', 'updated', 'found') AND coalesce(new_ts, r.ts) IS NULL THEN
        RAISE EXCEPTION 'A recap in Slack needs its message ts';
    END IF;
    shown := CASE WHEN result = 'found' THEN r.inflight_revision ELSE rev END;
    next_status := CASE
        WHEN result IN ('posted', 'updated', 'found') THEN
            CASE WHEN r.revision > shown OR r.needs_refresh THEN 'queued' ELSE 'posted' END
        WHEN result = 'absent' THEN 'in_flight'
        WHEN result = 'rejected' THEN 'failed'
        ELSE 'uncertain'
    END;

    INSERT INTO slack_recap_attempts (meeting_id, revision, attempt_no, worker_id, outcome, detail)
        VALUES (mid, rev, r.attempts, worker, result, detail);
    UPDATE slack_recaps SET
        status = next_status,
        ts = coalesce(new_ts, ts),
        posted_revision = CASE WHEN result IN ('posted', 'updated', 'found') THEN shown ELSE posted_revision END,
        needs_refresh = CASE WHEN result IN ('posted', 'updated', 'found') THEN false ELSE needs_refresh END,
        attempts = CASE WHEN result IN ('posted', 'updated', 'found') THEN 0 ELSE attempts END,
        claimed_by = CASE WHEN next_status = 'in_flight' THEN claimed_by END,
        lease_until = CASE WHEN next_status = 'in_flight' THEN lease_until END,
        last_error = CASE WHEN result IN ('posted', 'updated', 'found') THEN NULL
                          ELSE coalesce(detail, last_error) END,
        updated_at = now()
    WHERE meeting_id = mid;
    RETURN next_status;
END;
$$;
COMMIT;
