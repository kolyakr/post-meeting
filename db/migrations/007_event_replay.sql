-- Serialize transcript-ready events and keep the result of a completed event.
BEGIN;
SET LOCAL search_path TO meeting_app;

CREATE TABLE IF NOT EXISTS transcript_events (
    meeting_id text NOT NULL,
    part_id text NOT NULL,
    claim_token uuid NOT NULL DEFAULT gen_random_uuid(),
    lease_until timestamptz NOT NULL,
    started_at timestamptz NOT NULL,
    action_refs jsonb,
    result jsonb,
    PRIMARY KEY (meeting_id, part_id),
    FOREIGN KEY (meeting_id, part_id) REFERENCES transcript_parts ON DELETE CASCADE
);

CREATE OR REPLACE FUNCTION claim_transcript_event(input jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    mid text := input->>'meeting_id';
    pid text := input->>'part_id';
    event transcript_events%ROWTYPE;
    previous_refs jsonb;
BEGIN
    -- Also validates the payload on replay and locks the meeting before its event.
    PERFORM store_transcript(input);
    SELECT * INTO event FROM transcript_events WHERE meeting_id=mid AND part_id=pid FOR UPDATE;
    IF NOT FOUND THEN
        IF EXISTS (SELECT 1 FROM resolution_outputs WHERE meeting_id=mid AND part_id=pid) THEN
            SELECT coalesce(jsonb_agg(jsonb_build_object('part_id', pid, 'action_id', a.action_id)
                                      ORDER BY a.action_id), '[]'::jsonb)
              INTO previous_refs FROM actions a WHERE a.meeting_id=mid AND a.part_id=pid;
        END IF;
        INSERT INTO transcript_events (meeting_id, part_id, started_at, lease_until, action_refs)
        VALUES (mid, pid, clock_timestamp(), clock_timestamp() + interval '2 minutes', previous_refs)
        RETURNING * INTO event;
    ELSIF event.result IS NOT NULL THEN
        RETURN jsonb_build_object('status', 'completed', 'result', event.result);
    ELSIF event.lease_until > clock_timestamp() THEN
        RETURN jsonb_build_object('status', 'processing');
    ELSE
        UPDATE transcript_events SET claim_token=gen_random_uuid(),
            started_at=clock_timestamp(), lease_until=clock_timestamp() + interval '2 minutes'
        WHERE meeting_id=mid AND part_id=pid RETURNING * INTO event;
    END IF;
    RETURN jsonb_build_object('status', 'claimed', 'token', event.claim_token,
                              'resolved', event.action_refs IS NOT NULL);
END;
$$;

CREATE OR REPLACE FUNCTION store_event_resolution(
    mid text, pid text, token uuid, candidates jsonb, decisions_input jsonb
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    event transcript_events%ROWTYPE;
    refs jsonb;
BEGIN
    -- Distinct parts can arrive together. Compare actions under the same meeting lock.
    PERFORM 1 FROM meetings WHERE meeting_id=mid FOR UPDATE;
    SELECT * INTO event FROM transcript_events WHERE meeting_id=mid AND part_id=pid FOR UPDATE;
    IF NOT FOUND OR event.claim_token IS DISTINCT FROM token OR event.result IS NOT NULL THEN
        RAISE EXCEPTION 'Transcript event claim is no longer active';
    END IF;

    -- Reuse the existing evidence validation and save the original resolution snapshot.
    PERFORM store_resolution(mid, pid, candidates, decisions_input);
    IF event.action_refs IS NOT NULL THEN
        RETURN event.action_refs;
    END IF;

    -- Suppress only a clear match with an existing action. Keep late cues and the
    -- resolution snapshot intact, including the original wording of repeated candidates.
    WITH matches AS (
        SELECT late.action_id, min(previous.part_id) AS original_part,
               min(previous.action_id) AS original_action
        FROM actions late JOIN actions previous ON previous.meeting_id=late.meeting_id
            AND previous.part_id<>late.part_id AND previous.owner_id=late.owner_id
            AND previous.due_on IS NOT DISTINCT FROM late.due_on
            AND lower(btrim(regexp_replace(previous.description, '[[:space:]]+', ' ', 'g')))
                = lower(btrim(regexp_replace(late.description, '[[:space:]]+', ' ', 'g')))
        WHERE late.meeting_id=mid AND late.part_id=pid AND late.status='approved'
        GROUP BY late.action_id HAVING count(*)=1
    ), removed AS (
        DELETE FROM actions a USING matches m
        WHERE a.meeting_id=mid AND a.part_id=pid AND a.action_id=m.action_id
        RETURNING m.action_id, m.original_part, m.original_action
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object('part_id', ref.part_id, 'action_id', ref.action_id)
                             ORDER BY ref.part_id, ref.action_id), '[]'::jsonb)
      INTO refs
    FROM (
        SELECT DISTINCT coalesce(r.original_part, pid) AS part_id,
                        coalesce(r.original_action, item.value->>'id') AS action_id
        FROM jsonb_array_elements(candidates) AS item
        LEFT JOIN removed r ON r.action_id=item.value->>'id'
    ) ref;

    UPDATE transcript_events SET action_refs=refs WHERE meeting_id=mid AND part_id=pid;
    RETURN refs;
END;
$$;

CREATE OR REPLACE FUNCTION finish_transcript_event(
    mid text, pid text, token uuid, team text, channel text, users jsonb
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    event transcript_events%ROWTYPE;
    run uuid;
    delivery jsonb;
    output jsonb;
BEGIN
    PERFORM 1 FROM meetings WHERE meeting_id=mid FOR UPDATE;
    SELECT * INTO event FROM transcript_events WHERE meeting_id=mid AND part_id=pid FOR UPDATE;
    IF NOT FOUND OR event.claim_token IS DISTINCT FROM token OR event.action_refs IS NULL THEN
        RAISE EXCEPTION 'Transcript event has no active resolved claim';
    END IF;
    IF event.result IS NOT NULL THEN
        RETURN event.result;
    END IF;

    delivery := sync_delivery(mid, team, channel, users);
    -- Parts processed before this migration may already have a telemetry run.
    SELECT run_id INTO run FROM processing_runs WHERE meeting_id=mid AND part_id=pid
        ORDER BY completed_at, run_id LIMIT 1;
    IF NOT FOUND THEN
        INSERT INTO processing_runs (meeting_id, part_id, started_at, completed_at)
        VALUES (mid, pid, event.started_at, greatest(event.started_at, clock_timestamp()))
        RETURNING run_id INTO run;
    END IF;
    output := jsonb_build_object('delivery', delivery, 'run_id', run, 'actions', event.action_refs);
    UPDATE transcript_events SET result=output WHERE meeting_id=mid AND part_id=pid;
    RETURN output;
END;
$$;

REVOKE ALL ON FUNCTION claim_transcript_event(jsonb),
    store_event_resolution(text, text, uuid, jsonb, jsonb),
    finish_transcript_event(text, text, uuid, text, text, jsonb) FROM PUBLIC;
COMMIT;
