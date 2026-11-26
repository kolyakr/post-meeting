BEGIN;
CREATE SCHEMA IF NOT EXISTS meeting_app;
SET LOCAL search_path TO meeting_app;

CREATE TABLE IF NOT EXISTS meetings (
    meeting_id text PRIMARY KEY,
    started_at timestamptz NOT NULL,
    timezone text NOT NULL
);
CREATE TABLE IF NOT EXISTS transcript_parts (
    meeting_id text REFERENCES meetings,
    part_id text,
    fixture_snapshot jsonb NOT NULL,
    PRIMARY KEY (meeting_id, part_id)
);
CREATE TABLE IF NOT EXISTS cues (
    meeting_id text,
    part_id text,
    cue_id text,
    start_ms integer NOT NULL CHECK (start_ms >= 0),
    end_ms integer NOT NULL CHECK (end_ms > start_ms),
    speaker text,
    original_text text NOT NULL,
    PRIMARY KEY (meeting_id, part_id, cue_id),
    FOREIGN KEY (meeting_id, part_id) REFERENCES transcript_parts
);
CREATE TABLE IF NOT EXISTS actions (
    meeting_id text,
    part_id text,
    action_id text,
    cue_id text NOT NULL,
    description text NOT NULL,
    owner_id text,
    due_on date,
    status text NOT NULL CHECK (status IN ('approved', 'needs_review')),
    PRIMARY KEY (meeting_id, part_id, action_id),
    FOREIGN KEY (meeting_id, part_id, cue_id) REFERENCES cues,
    CHECK (status <> 'approved' OR owner_id IS NOT NULL)
);
CREATE TABLE IF NOT EXISTS decisions (
    meeting_id text,
    part_id text,
    cue_id text,
    decision_text text NOT NULL,
    PRIMARY KEY (meeting_id, part_id, cue_id, decision_text),
    FOREIGN KEY (meeting_id, part_id, cue_id) REFERENCES cues
);

-- Only the fixed-response demo uses this entry point. A changed fixture must
-- use a fresh identity so a replay cannot silently overwrite prior evidence.
CREATE OR REPLACE FUNCTION replay_fixture(payload jsonb) RETURNS jsonb
LANGUAGE plpgsql SET search_path = meeting_app, pg_temp AS $$
DECLARE
    mid text := payload->>'meeting_id';
    pid text := payload->>'part_id';
    saved jsonb;
    tasks jsonb;
    reviews integer;
    recap_decisions jsonb;
BEGIN
    IF (payload->'version') IS DISTINCT FROM '1'::jsonb THEN
        RAISE EXCEPTION 'Expected fixture contract version 1';
    END IF;
    INSERT INTO meetings VALUES (mid, (payload->>'started_at')::timestamptz, payload->>'timezone')
        ON CONFLICT DO NOTHING;
    INSERT INTO transcript_parts VALUES (mid, pid, payload) ON CONFLICT DO NOTHING;
    IF FOUND THEN
        INSERT INTO cues
            SELECT mid, pid, id, start_ms, end_ms, speaker, text
            FROM jsonb_to_recordset(payload->'cues')
            AS c(id text, start_ms int, end_ms int, speaker text, text text);
        INSERT INTO actions
            SELECT mid, pid, id, cue_id, description, owner_id, due_on,
                   CASE WHEN owner_id IS NULL THEN 'needs_review' ELSE 'approved' END
            FROM jsonb_to_recordset(payload->'actions')
            AS a(id text, cue_id text, description text, owner_id text, due_on date);
        INSERT INTO decisions
            SELECT mid, pid, cue_id, text FROM jsonb_to_recordset(payload->'decisions')
            AS d(cue_id text, text text);
    ELSE
        SELECT fixture_snapshot INTO STRICT saved FROM transcript_parts
            WHERE meeting_id = mid AND part_id = pid;
        IF saved <> payload THEN
            RAISE EXCEPTION 'Fixture content changed for existing meeting and part';
        END IF;
    END IF;

    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'id', a.action_id, 'description', a.description, 'owner_id', a.owner_id,
        'due_on', a.due_on, 'start_ms', c.start_ms, 'quote', c.original_text
    ) ORDER BY a.action_id) FILTER (WHERE a.status = 'approved'), '[]'::jsonb),
    count(*) FILTER (WHERE a.status = 'needs_review')
    INTO tasks, reviews FROM actions a JOIN cues c USING (meeting_id, part_id, cue_id)
    WHERE a.meeting_id = mid AND a.part_id = pid;
    SELECT coalesce(jsonb_agg(decision_text ORDER BY cue_id, decision_text), '[]'::jsonb)
        INTO recap_decisions FROM decisions WHERE meeting_id = mid AND part_id = pid;
    RETURN jsonb_build_object('mode', 'preview', 'meeting_id', mid, 'part_id', pid,
        'tasks', tasks, 'decisions', recap_decisions, 'pending_reviews', reviews);
END;
$$;
COMMIT;
