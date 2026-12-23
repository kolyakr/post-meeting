BEGIN;
SET LOCAL search_path TO meeting_app;

-- One row per Slack message whose recording the workflow has picked up. The
-- channel is polled, so the claim is what keeps a recording from running twice.
CREATE TABLE IF NOT EXISTS slack_recordings (
    channel_id text NOT NULL CHECK (btrim(channel_id) <> ''),
    message_ts text NOT NULL CHECK (message_ts ~ '^[0-9]+\.[0-9]+$'),
    status text NOT NULL DEFAULT 'processing' CHECK (status IN ('processing', 'completed', 'failed')),
    attempts integer NOT NULL DEFAULT 1 CHECK (attempts BETWEEN 1 AND 3),
    claimed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id, message_ts)
);

-- Claim the oldest candidate that is new, failed fewer than three times, or was
-- abandoned by a stopped run. Returns null when there is nothing to do.
CREATE OR REPLACE FUNCTION claim_slack_recording(channel text, candidates jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE candidate text; used integer;
BEGIN
    FOR candidate IN SELECT value FROM jsonb_array_elements_text(candidates) ORDER BY value::numeric LOOP
        INSERT INTO slack_recordings AS r (channel_id, message_ts) VALUES (channel, candidate)
            ON CONFLICT (channel_id, message_ts) DO UPDATE
                SET status = 'processing', attempts = r.attempts + 1, claimed_at = now()
                WHERE r.attempts < 3 AND (r.status = 'failed'
                      OR (r.status = 'processing' AND r.claimed_at < now() - interval '30 minutes'))
            RETURNING r.attempts INTO used;
        IF FOUND THEN RETURN jsonb_build_object('ts', candidate, 'attempt', used); END IF;
    END LOOP;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION claim_slack_recording(text, jsonb) FROM PUBLIC;

-- Close a claim. "final" tells the workflow that no further attempt will follow.
CREATE OR REPLACE FUNCTION finish_slack_recording(channel text, ts text, succeeded boolean) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE used integer;
BEGIN
    UPDATE slack_recordings SET status = CASE WHEN succeeded THEN 'completed' ELSE 'failed' END
        WHERE channel_id = channel AND message_ts = ts AND status = 'processing' RETURNING attempts INTO used;
    IF NOT FOUND THEN RAISE EXCEPTION 'Unknown Slack recording claim'; END IF;
    RETURN jsonb_build_object('ts', ts, 'final', succeeded OR used >= 3);
END;
$$;
REVOKE ALL ON FUNCTION finish_slack_recording(text, text, boolean) FROM PUBLIC;
COMMIT;
