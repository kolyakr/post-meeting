BEGIN;
SET LOCAL search_path TO meeting_app;

-- A row is recorded after a processing attempt finishes. Unfinished attempts
-- do not contribute a fabricated duration.
CREATE TABLE IF NOT EXISTS processing_runs (
    run_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    meeting_id text NOT NULL,
    part_id text NOT NULL,
    started_at timestamptz NOT NULL,
    completed_at timestamptz NOT NULL CHECK (completed_at >= started_at),
    FOREIGN KEY (meeting_id, part_id) REFERENCES transcript_parts
);

CREATE OR REPLACE VIEW meeting_telemetry AS
SELECT m.meeting_id,
    (SELECT count(*) FROM actions a WHERE a.meeting_id = m.meeting_id AND a.status = 'needs_review') AS pending_reviews,
    (SELECT count(*) FROM linear_deliveries l WHERE l.meeting_id = m.meeting_id AND l.status = 'failed') +
    (SELECT count(*) FROM slack_recaps s WHERE s.meeting_id = m.meeting_id AND s.status = 'failed') AS delivery_failures,
    (SELECT avg(extract(epoch FROM (r.completed_at - r.started_at))) FROM processing_runs r WHERE r.meeting_id = m.meeting_id) AS processing_seconds
FROM meetings m;

-- Reconcile durable delivery state after extraction, chair review, or a worker
-- result. Only already-approved, evidence-backed actions are queued; the
-- recap contains confirmed links rather than reservations or provider guesses.
CREATE OR REPLACE FUNCTION sync_delivery(mid text, team text, channel text, users jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE item record; links jsonb; pending integer; revision integer;
BEGIN
    IF nullif(btrim(team), '') IS NULL OR nullif(btrim(channel), '') IS NULL
       OR jsonb_typeof(users) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Delivery destination and user mapping are required';
    END IF;
    PERFORM 1 FROM meetings WHERE meeting_id = mid FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Unknown meeting'; END IF;
    FOR item IN
        SELECT a.part_id, a.action_id, a.owner_id, c.original_text
        FROM actions a JOIN cues c USING (meeting_id, part_id, cue_id)
        WHERE a.meeting_id = mid AND a.status = 'approved'
        ORDER BY a.part_id, a.action_id
        FOR UPDATE OF a
    LOOP
        IF nullif(btrim(item.original_text), '') IS NULL OR
           jsonb_typeof(users->item.owner_id) IS DISTINCT FROM 'string' OR
           nullif(btrim(users->>item.owner_id), '') IS NULL THEN
            RAISE EXCEPTION 'Approved action lacks evidence or destination user';
        END IF;
        PERFORM approve_and_enqueue(mid, item.part_id, item.action_id, item.owner_id,
                                    team, users->>item.owner_id);
    END LOOP;
    SELECT count(*) INTO pending FROM actions WHERE meeting_id = mid AND status = 'needs_review';
    SELECT coalesce(jsonb_agg(jsonb_build_object('action_id', a.action_id, 'identifier', d.issue_identifier,
               'url', d.issue_url, 'due_on', a.due_on) ORDER BY a.part_id, a.action_id), '[]'::jsonb)
      INTO links FROM linear_deliveries d JOIN actions a USING (meeting_id, part_id, action_id)
     WHERE d.meeting_id = mid AND d.status = 'delivered' AND a.status = 'approved';
    revision := request_slack_recap(mid, channel, links, pending);
    RETURN jsonb_build_object('meeting_id', mid, 'links', links, 'pending_reviews', pending, 'recap_revision', revision);
END;
$$;
REVOKE ALL ON FUNCTION sync_delivery(text, text, text, jsonb) FROM PUBLIC;
COMMIT;
