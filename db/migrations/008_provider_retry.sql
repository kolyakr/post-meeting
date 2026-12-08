BEGIN;
SET LOCAL search_path TO meeting_app;

-- Scope an extraction result and its last terminal outcome to the stored transcript.
CREATE TABLE IF NOT EXISTS extraction_outcomes (
    meeting_id text NOT NULL,
    part_id text NOT NULL,
    status text NOT NULL CHECK (status IN ('succeeded', 'failed')),
    attempts integer NOT NULL CHECK (attempts BETWEEN 1 AND 5),
    error_code text CHECK (error_code IN ('rate_limited', 'invalid_output', 'provider_error')),
    result jsonb,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (meeting_id, part_id),
    FOREIGN KEY (meeting_id, part_id) REFERENCES transcript_parts ON DELETE CASCADE,
    CHECK ((status = 'succeeded' AND result IS NOT NULL AND error_code IS NULL)
        OR (status = 'failed' AND result IS NULL AND error_code IS NOT NULL))
);

CREATE OR REPLACE FUNCTION saved_extraction(mid text, pid text) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
    SELECT result FROM extraction_outcomes WHERE meeting_id=mid AND part_id=pid AND status='succeeded';
$$;

CREATE OR REPLACE FUNCTION record_extraction_outcome(mid text, pid text, outcome jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE
    outcome_status text := outcome->>'status';
    attempt_count integer;
    code text := outcome->>'error_code';
    validated jsonb := outcome->'result';
    saved extraction_outcomes%ROWTYPE;
BEGIN
    IF jsonb_typeof(outcome->'attempts') IS DISTINCT FROM 'number'
       OR (outcome->>'attempts') !~ '^[1-5]$' THEN
        RAISE EXCEPTION 'Invalid extraction attempt count';
    END IF;
    attempt_count := (outcome->>'attempts')::integer;

    IF outcome_status = 'succeeded' THEN
        IF code IS NOT NULL OR jsonb_typeof(validated->'actions') IS DISTINCT FROM 'array'
           OR jsonb_typeof(validated->'decisions') IS DISTINCT FROM 'array' THEN
            RAISE EXCEPTION 'Invalid validated extraction';
        END IF;
        validated := jsonb_build_object('actions', validated->'actions', 'decisions', validated->'decisions');
    ELSIF outcome_status = 'failed' THEN
        IF code IS NULL OR code NOT IN ('rate_limited', 'invalid_output', 'provider_error')
           OR validated IS NOT NULL THEN
            RAISE EXCEPTION 'Invalid extraction failure';
        END IF;
    ELSE
        RAISE EXCEPTION 'Invalid extraction outcome';
    END IF;

    INSERT INTO extraction_outcomes(meeting_id, part_id, status, attempts, error_code, result)
    VALUES (mid, pid, outcome_status, attempt_count, code, validated)
    ON CONFLICT (meeting_id, part_id) DO UPDATE
       SET status=EXCLUDED.status, attempts=EXCLUDED.attempts, error_code=EXCLUDED.error_code,
           result=EXCLUDED.result, updated_at=clock_timestamp()
       WHERE extraction_outcomes.status='failed';

    IF outcome_status = 'failed' THEN
        -- A failing execution ends here, even if another execution saved a valid result.
        RETURN jsonb_build_object('status', 'failed', 'attempts', attempt_count, 'error_code', code);
    END IF;
    SELECT * INTO STRICT saved FROM extraction_outcomes WHERE meeting_id=mid AND part_id=pid;
    RETURN jsonb_build_object('status', 'succeeded', 'attempts', saved.attempts, 'result', saved.result);
END;
$$;

REVOKE ALL ON FUNCTION saved_extraction(text, text), record_extraction_outcome(text, text, jsonb) FROM PUBLIC;
COMMIT;
