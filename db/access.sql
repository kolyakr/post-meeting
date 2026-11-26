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
REVOKE ALL ON FUNCTION meeting_app.replay_fixture(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION meeting_app.replay_fixture(jsonb) TO meeting_writer;
COMMIT;
