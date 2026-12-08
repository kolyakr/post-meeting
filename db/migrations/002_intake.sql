BEGIN;
SET LOCAL search_path TO meeting_app;

CREATE TABLE IF NOT EXISTS intake_uploads (
    meeting_id text NOT NULL,
    part_id text NOT NULL,
    payload jsonb NOT NULL,
    accepted_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (meeting_id, part_id)
);
ALTER TABLE intake_uploads ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'accepted';
ALTER TABLE intake_uploads ADD COLUMN IF NOT EXISTS error_code text;
ALTER TABLE intake_uploads ADD COLUMN IF NOT EXISTS result jsonb;

CREATE OR REPLACE FUNCTION accept_upload(input jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    normalized jsonb;
    saved jsonb;
    stored_result jsonb;
    stored_status text;
    stored_error text;
    track jsonb;
    created boolean;
BEGIN
    IF nullif(input->>'meeting_id', '') IS NULL OR nullif(input->>'part_id', '') IS NULL
       OR nullif(input->>'started_at', '') IS NULL OR nullif(input->>'timezone', '') IS NULL
       OR (input->>'started_at') !~ '(Z|[+-][0-9]{2}:[0-9]{2})$'
       OR jsonb_typeof(input->'tracks') IS DISTINCT FROM 'array'
       OR jsonb_array_length(input->'tracks') = 0 THEN
        RAISE EXCEPTION 'Invalid upload metadata';
    END IF;
    PERFORM (input->>'started_at')::timestamptz;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_timezone_names WHERE name = input->>'timezone') THEN
        RAISE EXCEPTION 'Invalid upload timezone';
    END IF;
    FOR track IN SELECT * FROM jsonb_array_elements(input->'tracks') LOOP
        IF nullif(track->>'speaker', '') IS NULL OR nullif(track->>'data', '') IS NULL
           OR octet_length(decode(track->>'data', 'base64')) = 0 THEN
            RAISE EXCEPTION 'Invalid upload track';
        END IF;
    END LOOP;
    SELECT jsonb_set(input, '{tracks}', jsonb_agg(t ORDER BY t->>'data', t->>'speaker'))
        INTO normalized FROM jsonb_array_elements(input->'tracks') AS t;
    INSERT INTO intake_uploads (meeting_id, part_id, payload)
        VALUES (input->>'meeting_id', input->>'part_id', normalized)
        ON CONFLICT DO NOTHING;
    created := FOUND;
    SELECT payload, result, status, error_code INTO STRICT saved, stored_result, stored_status, stored_error FROM intake_uploads
        WHERE meeting_id = input->>'meeting_id' AND part_id = input->>'part_id';
    IF saved <> normalized THEN
        RAISE EXCEPTION 'Conflicting upload for existing meeting and part';
    END IF;
    RETURN jsonb_build_object('meeting_id', input->>'meeting_id', 'part_id', input->>'part_id', 'duplicate', NOT created,
                              'result', stored_result, 'status', stored_status, 'error_code', stored_error);
END;
$$;
REVOKE ALL ON FUNCTION accept_upload(jsonb) FROM PUBLIC;

CREATE OR REPLACE FUNCTION record_intake_error(mid text, pid text, reason text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
BEGIN
    IF reason NOT IN ('conversion_failed', 'upload_limit_exceeded', 'transcription_failed', 'invalid_transcription') THEN
        RAISE EXCEPTION 'Invalid intake error code';
    END IF;
    UPDATE intake_uploads SET status = 'failed', error_code = reason
        WHERE meeting_id = mid AND part_id = pid AND status <> 'completed';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Unknown intake upload';
    END IF;
    RETURN jsonb_build_object('meeting_id', mid, 'part_id', pid, 'status', 'failed', 'error_code', reason);
END;
$$;
REVOKE ALL ON FUNCTION record_intake_error(text, text, text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION complete_intake(output jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE stored jsonb;
BEGIN
    IF jsonb_typeof(output->'cues') IS DISTINCT FROM 'array'
       OR jsonb_typeof(output->'dropped_segments') IS DISTINCT FROM 'number'
       OR (output->>'dropped_segments')::int < 0 THEN
        RAISE EXCEPTION 'Invalid intake result';
    END IF;
    SELECT result INTO stored FROM intake_uploads
        WHERE meeting_id = output->>'meeting_id' AND part_id = output->>'part_id' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Unknown intake upload';
    END IF;
    IF stored IS NOT NULL AND stored <> output THEN
        RAISE EXCEPTION 'Conflicting intake result';
    END IF;
    UPDATE intake_uploads SET status = 'completed', error_code = NULL, result = output
        WHERE meeting_id = output->>'meeting_id' AND part_id = output->>'part_id';
    RETURN output;
END;
$$;
REVOKE ALL ON FUNCTION complete_intake(jsonb) FROM PUBLIC;
COMMIT;
