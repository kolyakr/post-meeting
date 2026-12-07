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
COMMIT;
