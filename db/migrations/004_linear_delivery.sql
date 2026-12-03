-- Durable Linear delivery queue (issue #12).
--
-- Each approved action gets one reserved Linear issue UUID. A worker claims a
-- delivery under a lease, records every create attempt before calling Linear,
-- and after an uncertain result checks the reserved UUID before retrying.
--
-- Status flow:
--   queued -> in_flight -> delivered
--                       -> uncertain (timeout or inaccessible lookup) -> in_flight ...
--                       -> failed    (rejected, or retry limit reached)
-- An in_flight row whose lease expired is treated like uncertain: its worker
-- may have crashed after Linear accepted issueCreate.
BEGIN;
SET LOCAL search_path TO meeting_app;

CREATE TABLE IF NOT EXISTS linear_deliveries (
    issue_uuid uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    meeting_id text NOT NULL,
    part_id text NOT NULL,
    action_id text NOT NULL,
    team_id text NOT NULL CHECK (team_id <> ''),
    assignee_id text NOT NULL CHECK (assignee_id <> ''),
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'in_flight', 'uncertain', 'delivered', 'failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
    claimed_by text,
    lease_until timestamptz,
    issue_identifier text,
    issue_url text,
    last_error text,
    enqueued_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (meeting_id, part_id, action_id),
    FOREIGN KEY (meeting_id, part_id, action_id) REFERENCES actions,
    CHECK (status <> 'delivered' OR issue_url IS NOT NULL),
    CHECK (status <> 'in_flight' OR (claimed_by IS NOT NULL AND lease_until IS NOT NULL))
);

-- One row per observed outcome. attempt_no is the create attempt it belongs to
-- (0 when no create has started yet).
CREATE TABLE IF NOT EXISTS linear_delivery_attempts (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    issue_uuid uuid NOT NULL REFERENCES linear_deliveries,
    attempt_no integer NOT NULL,
    worker_id text NOT NULL,
    outcome text NOT NULL
        CHECK (outcome IN ('created', 'found', 'absent', 'inaccessible', 'timeout', 'rejected')),
    detail text,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Approve an action and reserve its Linear issue UUID in one transaction.
-- Repeating the call with the same destination returns the same UUID.
CREATE OR REPLACE FUNCTION approve_and_enqueue(
    mid text, pid text, aid text, owner text, team text, assignee text,
    retry_limit integer DEFAULT 3
) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    act actions%ROWTYPE;
    roster jsonb;
    existing linear_deliveries%ROWTYPE;
    reserved uuid;
BEGIN
    SELECT a.* INTO act FROM actions a
        WHERE a.meeting_id = mid AND a.part_id = pid AND a.action_id = aid FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Unknown action %/%/%', mid, pid, aid;
    END IF;
    SELECT fixture_snapshot->'roster' INTO roster FROM transcript_parts
        WHERE meeting_id = mid AND part_id = pid;
    IF owner IS NULL OR NOT coalesce(roster ? owner, false) THEN
        RAISE EXCEPTION 'Owner % is not in the meeting roster', owner;
    END IF;
    IF act.status = 'approved' AND act.owner_id <> owner THEN
        RAISE EXCEPTION 'Action % is already approved for %', aid, act.owner_id;
    END IF;

    UPDATE actions SET status = 'approved', owner_id = owner
        WHERE meeting_id = mid AND part_id = pid AND action_id = aid;
    INSERT INTO linear_deliveries (meeting_id, part_id, action_id, team_id, assignee_id, max_attempts)
        VALUES (mid, pid, aid, team, assignee, retry_limit)
        ON CONFLICT (meeting_id, part_id, action_id) DO NOTHING
        RETURNING issue_uuid INTO reserved;
    IF reserved IS NULL THEN
        SELECT * INTO existing FROM linear_deliveries
            WHERE meeting_id = mid AND part_id = pid AND action_id = aid;
        IF existing.team_id <> team OR existing.assignee_id <> assignee THEN
            RAISE EXCEPTION 'Action % is already queued for another Linear destination', aid;
        END IF;
        reserved := existing.issue_uuid;
    END IF;
    RETURN reserved;
END;
$$;

-- Claim the oldest deliverable item under a lease. SKIP LOCKED keeps two
-- workers from taking the same row; the lease keeps it theirs after commit.
-- only_meeting limits the claim to one meeting (used by tests and replays).
CREATE OR REPLACE FUNCTION claim_linear_delivery(
    worker text, lease_seconds integer, only_meeting text DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    d linear_deliveries%ROWTYPE;
    payload jsonb;
BEGIN
    IF worker IS NULL OR worker = '' OR lease_seconds IS NULL OR lease_seconds <= 0 THEN
        RAISE EXCEPTION 'A worker name and a positive lease are required';
    END IF;
    SELECT * INTO d FROM linear_deliveries
        WHERE (only_meeting IS NULL OR meeting_id = only_meeting)
          AND (status IN ('queued', 'uncertain')
               OR (status = 'in_flight' AND lease_until < now()))
        ORDER BY enqueued_at, issue_uuid
        LIMIT 1 FOR UPDATE SKIP LOCKED;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    UPDATE linear_deliveries
        SET status = 'in_flight', claimed_by = worker,
            lease_until = now() + make_interval(secs => lease_seconds), updated_at = now()
        WHERE issue_uuid = d.issue_uuid;

    SELECT jsonb_build_object(
        'issue_uuid', d.issue_uuid,
        -- Any earlier create may have reached Linear, so look the UUID up first.
        'needs_lookup', d.attempts > 0,
        'attempts', d.attempts, 'max_attempts', d.max_attempts,
        'team_id', d.team_id, 'assignee_id', d.assignee_id,
        'meeting_id', d.meeting_id, 'part_id', d.part_id, 'action_id', d.action_id,
        'title', a.description, 'due_on', a.due_on,
        'quote', c.original_text, 'start_ms', c.start_ms)
    INTO payload
    FROM actions a JOIN cues c USING (meeting_id, part_id, cue_id)
    WHERE a.meeting_id = d.meeting_id AND a.part_id = d.part_id AND a.action_id = d.action_id;
    RETURN payload;
END;
$$;

-- Lock a delivery that the caller must currently hold.
CREATE OR REPLACE FUNCTION held_linear_delivery(reserved uuid, worker text)
RETURNS linear_deliveries
LANGUAGE plpgsql SET search_path = meeting_app, pg_temp AS $$
DECLARE
    d linear_deliveries%ROWTYPE;
BEGIN
    SELECT * INTO d FROM linear_deliveries WHERE issue_uuid = reserved FOR UPDATE;
    IF NOT FOUND OR d.status <> 'in_flight' OR d.claimed_by IS DISTINCT FROM worker THEN
        RAISE EXCEPTION 'Worker % does not hold delivery %', worker, reserved;
    END IF;
    RETURN d;
END;
$$;

-- Count a create attempt before calling Linear. Returns false and marks the
-- delivery failed when the retry limit is already used up.
CREATE OR REPLACE FUNCTION begin_linear_create(reserved uuid, worker text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    d linear_deliveries%ROWTYPE := held_linear_delivery(reserved, worker);
BEGIN
    IF d.attempts >= d.max_attempts THEN
        UPDATE linear_deliveries
            SET status = 'failed', claimed_by = NULL, lease_until = NULL, updated_at = now(),
                last_error = format('Retry limit of %s create attempts reached', d.max_attempts)
            WHERE issue_uuid = reserved;
        RETURN false;
    END IF;
    UPDATE linear_deliveries SET attempts = attempts + 1, updated_at = now()
        WHERE issue_uuid = reserved;
    RETURN true;
END;
$$;

-- Record what the worker observed and move the delivery to its next status.
-- Returns the new status. 'absent' keeps the claim so the worker can retry
-- the create with the same reserved UUID.
CREATE OR REPLACE FUNCTION record_linear_result(
    reserved uuid, worker text, result text,
    identifier text DEFAULT NULL, url text DEFAULT NULL, detail text DEFAULT NULL
) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    d linear_deliveries%ROWTYPE := held_linear_delivery(reserved, worker);
    next_status text;
BEGIN
    next_status := CASE result
        WHEN 'created' THEN 'delivered'
        WHEN 'found' THEN 'delivered'
        WHEN 'absent' THEN 'in_flight'
        WHEN 'inaccessible' THEN 'uncertain'
        WHEN 'timeout' THEN 'uncertain'
        WHEN 'rejected' THEN 'failed'
    END;
    IF next_status IS NULL THEN
        RAISE EXCEPTION 'Unknown Linear result %', result;
    END IF;
    IF next_status = 'delivered' AND (url IS NULL OR identifier IS NULL) THEN
        RAISE EXCEPTION 'A delivered issue needs its identifier and URL';
    END IF;

    INSERT INTO linear_delivery_attempts (issue_uuid, attempt_no, worker_id, outcome, detail)
        VALUES (reserved, d.attempts, worker, result, detail);
    UPDATE linear_deliveries SET
        status = next_status,
        claimed_by = CASE WHEN next_status = 'in_flight' THEN claimed_by END,
        lease_until = CASE WHEN next_status = 'in_flight' THEN lease_until END,
        issue_identifier = coalesce(identifier, issue_identifier),
        issue_url = coalesce(url, issue_url),
        last_error = CASE WHEN next_status = 'delivered' THEN NULL ELSE coalesce(detail, last_error) END,
        updated_at = now()
    WHERE issue_uuid = reserved;
    RETURN next_status;
END;
$$;
COMMIT;
