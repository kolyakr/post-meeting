BEGIN;
SET LOCAL search_path TO meeting_app;

CREATE TABLE IF NOT EXISTS intake_uploads (
    meeting_id text NOT NULL,
    part_id text NOT NULL,
    payload jsonb NOT NULL,
    accepted_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (meeting_id, part_id)
);

CREATE OR REPLACE FUNCTION accept_upload(input jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    normalized jsonb;
    saved jsonb;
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
    SELECT payload INTO STRICT saved FROM intake_uploads
        WHERE meeting_id = input->>'meeting_id' AND part_id = input->>'part_id';
    IF saved <> normalized THEN
        RAISE EXCEPTION 'Conflicting upload for existing meeting and part';
    END IF;
    RETURN jsonb_build_object('meeting_id', input->>'meeting_id', 'part_id', input->>'part_id', 'duplicate', NOT created);
END;
$$;
REVOKE ALL ON FUNCTION accept_upload(jsonb) FROM PUBLIC;
COMMIT;
