\getenv writer_password WORKFLOW_DB_PASSWORD
\getenv reader_password GRAFANA_DB_PASSWORD
BEGIN;
SELECT 'CREATE ROLE meeting_writer LOGIN'
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'meeting_writer') \gexec
SELECT 'CREATE ROLE meeting_reader LOGIN'
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'meeting_reader') \gexec
ALTER ROLE meeting_writer PASSWORD :'writer_password';
ALTER ROLE meeting_reader PASSWORD :'reader_password';
GRANT USAGE ON SCHEMA meeting_app TO meeting_writer, meeting_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA meeting_app TO meeting_reader, meeting_writer;
GRANT INSERT ON ALL TABLES IN SCHEMA meeting_app TO meeting_writer;
-- Older branches can share a database volume with the recording intake branch.
-- Do not accidentally expose stored uploads when granting access to other tables.
DO $$ BEGIN
  IF to_regclass('meeting_app.intake_uploads') IS NOT NULL THEN
    REVOKE ALL ON meeting_app.intake_uploads FROM meeting_reader, meeting_writer;
  END IF;
  IF to_regclass('meeting_app.resolution_outputs') IS NOT NULL THEN
    REVOKE ALL ON meeting_app.resolution_outputs FROM meeting_reader, meeting_writer;
  END IF;
END $$;
REVOKE ALL ON meeting_app.review_chairs, meeting_app.review_versions, meeting_app.review_submissions, meeting_app.review_audit
    FROM meeting_reader, meeting_writer;
GRANT EXECUTE ON FUNCTION meeting_app.get_review(text, text, text, text),
    meeting_app.submit_review(text, text, text, text, uuid, integer, text, text, text, date) TO meeting_writer;
GRANT EXECUTE ON FUNCTION meeting_app.accept_upload(jsonb) TO meeting_writer;
GRANT EXECUTE ON FUNCTION meeting_app.record_intake_error(text, text, text) TO meeting_writer;
GRANT EXECUTE ON FUNCTION meeting_app.complete_intake(jsonb) TO meeting_writer;
REVOKE ALL ON meeting_app.integration_settings FROM meeting_reader, meeting_writer;
REVOKE ALL ON meeting_app.integration_meetings FROM meeting_reader, meeting_writer;
REVOKE ALL ON meeting_app.slack_recordings FROM meeting_writer;
GRANT EXECUTE ON FUNCTION meeting_app.claim_slack_recording(text, jsonb),
    meeting_app.finish_slack_recording(text, text, boolean) TO meeting_writer;
GRANT EXECUTE ON FUNCTION meeting_app.integration_config() TO meeting_writer;
GRANT EXECUTE ON FUNCTION meeting_app.active_delivery_meetings(text, text) TO meeting_writer;
GRANT EXECUTE ON FUNCTION meeting_app.delivery_evidence(uuid) TO meeting_writer;
REVOKE ALL ON meeting_app.extraction_outcomes FROM meeting_reader, meeting_writer;
GRANT SELECT (meeting_id, part_id, status, attempts, error_code, updated_at)
    ON meeting_app.extraction_outcomes TO meeting_reader;
GRANT EXECUTE ON FUNCTION meeting_app.saved_extraction(text, text),
    meeting_app.record_extraction_outcome(text, text, jsonb) TO meeting_writer;
GRANT EXECUTE ON FUNCTION meeting_app.sync_delivery(text, text, text, jsonb) TO meeting_writer;
GRANT EXECUTE ON FUNCTION meeting_app.store_resolution(text, text, jsonb, jsonb) TO meeting_writer;
GRANT EXECUTE ON FUNCTION meeting_app.store_transcript(jsonb) TO meeting_writer;
REVOKE ALL ON meeting_app.transcript_events FROM meeting_reader, meeting_writer;
GRANT EXECUTE ON FUNCTION
    meeting_app.claim_transcript_event(jsonb),
    meeting_app.store_event_resolution(text, text, uuid, jsonb, jsonb),
    meeting_app.finish_transcript_event(text, text, uuid, text, text, jsonb)
    TO meeting_writer;
REVOKE ALL ON FUNCTION meeting_app.replay_fixture(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION meeting_app.replay_fixture(jsonb) TO meeting_writer;
-- Linear delivery queue (004): the writer changes delivery state only through
-- these functions, which run with the schema owner's rights.
REVOKE INSERT, UPDATE, DELETE ON meeting_app.linear_deliveries, meeting_app.linear_delivery_attempts
    FROM meeting_writer;
REVOKE ALL ON FUNCTION
    meeting_app.approve_and_enqueue(text, text, text, text, text, text, integer),
    meeting_app.claim_linear_delivery(text, integer, text),
    meeting_app.held_linear_delivery(uuid, text),
    meeting_app.begin_linear_create(uuid, text),
    meeting_app.record_linear_result(uuid, text, text, text, text, text)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    meeting_app.approve_and_enqueue(text, text, text, text, text, text, integer),
    meeting_app.claim_linear_delivery(text, integer, text),
    meeting_app.begin_linear_create(uuid, text),
    meeting_app.record_linear_result(uuid, text, text, text, text, text)
    TO meeting_writer;
-- Slack recap queue (005): the writer changes recap state only through these
-- functions, which run with the schema owner's rights.
REVOKE INSERT, UPDATE, DELETE ON meeting_app.slack_recaps, meeting_app.slack_recap_attempts
    FROM meeting_writer;
REVOKE ALL ON FUNCTION
    meeting_app.request_slack_recap(text, text, jsonb, integer, integer),
    meeting_app.claim_slack_recap(text, integer, text),
    meeting_app.begin_slack_post(text, text, integer),
    meeting_app.record_slack_result(text, text, integer, text, text, text)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    meeting_app.request_slack_recap(text, text, jsonb, integer, integer),
    meeting_app.claim_slack_recap(text, integer, text),
    meeting_app.begin_slack_post(text, text, integer),
    meeting_app.record_slack_result(text, text, integer, text, text, text)
    TO meeting_writer;
COMMIT;
