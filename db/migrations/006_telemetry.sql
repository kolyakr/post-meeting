BEGIN;
SET LOCAL search_path TO meeting_app;

-- Only a database administrator may configure the destinations used by the
-- authenticated integration form. Workflow input never supplies these values.
CREATE TABLE IF NOT EXISTS integration_settings (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    config jsonb NOT NULL CHECK (
        jsonb_typeof(config) IS NOT DISTINCT FROM 'object' AND
        jsonb_typeof(config->'team_id') IS NOT DISTINCT FROM 'string' AND nullif(btrim(config->>'team_id'), '') IS NOT NULL AND
        jsonb_typeof(config->'channel_id') IS NOT DISTINCT FROM 'string' AND nullif(btrim(config->>'channel_id'), '') IS NOT NULL AND
        jsonb_typeof(config->'assignable_users') IS NOT DISTINCT FROM 'object'
    )
);

CREATE OR REPLACE FUNCTION integration_config() RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE result jsonb;
BEGIN
    SELECT config INTO result FROM integration_settings WHERE singleton;
    IF result IS NULL THEN RAISE EXCEPTION 'Integration destinations have not been configured'; END IF;
    RETURN result;
END;
$$;
REVOKE ALL ON FUNCTION integration_config() FROM PUBLIC;

-- Remember each meeting's trusted destinations so an operator's worker can
-- discover it after the form returns and after later chair decisions.
CREATE TABLE IF NOT EXISTS integration_meetings (
    meeting_id text PRIMARY KEY REFERENCES meetings ON DELETE CASCADE,
    team_id text NOT NULL,
    channel_id text NOT NULL
);
CREATE OR REPLACE FUNCTION active_delivery_meetings(team text, channel text) RETURNS jsonb
LANGUAGE sql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
    SELECT coalesce(jsonb_agg(meeting_id ORDER BY meeting_id), '[]'::jsonb)
      FROM integration_meetings WHERE team_id = team AND channel_id = channel;
$$;
REVOKE ALL ON FUNCTION active_delivery_meetings(text, text) FROM PUBLIC;

-- Reconstruct every supporting cue from stored evidence, rather than passing
-- model-generated quotation text through to the delivery provider.
CREATE OR REPLACE FUNCTION delivery_evidence(reserved uuid) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE d linear_deliveries%ROWTYPE; item jsonb; ids jsonb; evidence_id text; cue cues%ROWTYPE;
        result jsonb := '[]'::jsonb;
BEGIN
    SELECT * INTO d FROM linear_deliveries WHERE issue_uuid=reserved;
    IF NOT FOUND THEN RAISE EXCEPTION 'Unknown reserved delivery'; END IF;
    SELECT action.value INTO item FROM resolution_outputs o
      CROSS JOIN LATERAL jsonb_array_elements(o.actions) action(value)
     WHERE o.meeting_id=d.meeting_id AND o.part_id=d.part_id AND action.value->>'id'=d.action_id;
    IF NOT FOUND THEN
        IF EXISTS (SELECT 1 FROM resolution_outputs WHERE meeting_id=d.meeting_id AND part_id=d.part_id) THEN
            RAISE EXCEPTION 'Action missing from resolution evidence';
        END IF;
        RETURN result;
    END IF;
    ids := item->'evidence_cue_ids';
    IF jsonb_typeof(ids) IS DISTINCT FROM 'array' OR jsonb_array_length(ids)=0 THEN
        RAISE EXCEPTION 'Missing delivery evidence';
    END IF;
    FOR evidence_id IN SELECT jsonb_array_elements_text(ids) LOOP
        SELECT * INTO cue FROM cues c WHERE c.meeting_id=d.meeting_id AND c.part_id=d.part_id AND c.cue_id=evidence_id;
        IF NOT FOUND OR nullif(btrim(cue.original_text), '') IS NULL THEN RAISE EXCEPTION 'Invalid delivery evidence'; END IF;
        result := result || jsonb_build_array(jsonb_build_object('cue_id', cue.cue_id, 'quote', cue.original_text, 'start_ms', cue.start_ms));
    END LOOP;
    RETURN result;
END;
$$;
REVOKE ALL ON FUNCTION delivery_evidence(uuid) FROM PUBLIC;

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

-- Keep original extraction wording and resolution reasons even after a chair
-- changes the live action. Repeated results never overwrite reviewed state.
CREATE TABLE IF NOT EXISTS resolution_outputs (
    meeting_id text NOT NULL,
    part_id text NOT NULL,
    actions jsonb NOT NULL,
    decisions jsonb NOT NULL,
    PRIMARY KEY (meeting_id, part_id),
    FOREIGN KEY (meeting_id, part_id) REFERENCES transcript_parts
);

CREATE OR REPLACE FUNCTION store_transcript(input jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE mid text := input->>'meeting_id'; pid text := input->>'part_id'; snapshot jsonb; saved jsonb;
        start_time timestamptz; zone text := input->>'timezone'; item jsonb; meeting_row meetings%ROWTYPE;
BEGIN
    IF input->'version' IS DISTINCT FROM '1'::jsonb OR jsonb_typeof(input->'meeting_id') IS DISTINCT FROM 'string' OR
       jsonb_typeof(input->'part_id') IS DISTINCT FROM 'string' OR nullif(btrim(mid), '') IS NULL OR nullif(btrim(pid), '') IS NULL OR
       jsonb_typeof(input->'roster') IS DISTINCT FROM 'object' OR jsonb_typeof(input->'cues') IS DISTINCT FROM 'array' OR
       jsonb_typeof(input->'started_at') IS DISTINCT FROM 'string' OR
       (input->>'started_at') !~ '(Z|[+-][0-9]{2}:[0-9]{2})$' OR
       NOT EXISTS (SELECT 1 FROM pg_catalog.pg_timezone_names WHERE name=zone) THEN
        RAISE EXCEPTION 'Invalid transcript metadata';
    END IF;
    start_time := (input->>'started_at')::timestamptz;
    snapshot := jsonb_build_object('version', 1, 'meeting_id', mid, 'part_id', pid,
       'started_at', input->'started_at', 'timezone', zone, 'roster', input->'roster', 'cues', input->'cues');
    INSERT INTO meetings(meeting_id, started_at, timezone) VALUES(mid, start_time, zone) ON CONFLICT DO NOTHING;
    SELECT * INTO STRICT meeting_row FROM meetings WHERE meeting_id=mid FOR UPDATE;
    IF meeting_row.started_at <> start_time OR meeting_row.timezone <> zone THEN RAISE EXCEPTION 'Conflicting meeting metadata'; END IF;
    SELECT fixture_snapshot INTO saved FROM transcript_parts WHERE meeting_id=mid AND part_id=pid;
    IF FOUND THEN
        IF saved <> snapshot THEN RAISE EXCEPTION 'Conflicting transcript'; END IF;
        RETURN jsonb_build_object('meeting_id', mid, 'part_id', pid, 'duplicate', true);
    END IF;
    INSERT INTO transcript_parts(meeting_id, part_id, fixture_snapshot) VALUES(mid, pid, snapshot);
    FOR item IN SELECT value FROM jsonb_array_elements(input->'cues') LOOP
        IF jsonb_typeof(item->'id') IS DISTINCT FROM 'string' OR nullif(btrim(item->>'id'), '') IS NULL OR
           jsonb_typeof(item->'text') IS DISTINCT FROM 'string' OR nullif(btrim(item->>'text'), '') IS NULL OR
           jsonb_typeof(item->'start_ms') IS DISTINCT FROM 'number' OR jsonb_typeof(item->'end_ms') IS DISTINCT FROM 'number' OR
           NOT (item ? 'speaker') OR jsonb_typeof(item->'speaker') NOT IN ('string', 'null') THEN
            RAISE EXCEPTION 'Invalid transcript cue';
        END IF;
        INSERT INTO cues(meeting_id, part_id, cue_id, start_ms, end_ms, speaker, original_text)
        VALUES(mid, pid, item->>'id', (item->>'start_ms')::integer, (item->>'end_ms')::integer,
               item->>'speaker', item->>'text');
    END LOOP;
    RETURN jsonb_build_object('meeting_id', mid, 'part_id', pid, 'duplicate', false);
END;
$$;
REVOKE ALL ON FUNCTION store_transcript(jsonb) FROM PUBLIC;

CREATE OR REPLACE FUNCTION store_resolution(mid text, pid text, candidates jsonb, decisions_input jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE saved resolution_outputs%ROWTYPE; item jsonb; cue cues%ROWTYPE; roster jsonb; evidence text;
BEGIN
    IF jsonb_typeof(candidates) IS DISTINCT FROM 'array' OR jsonb_typeof(decisions_input) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Expected resolved action and decision arrays';
    END IF;
    SELECT fixture_snapshot->'roster' INTO roster FROM transcript_parts
        WHERE meeting_id=mid AND part_id=pid FOR UPDATE;
    IF NOT FOUND OR jsonb_typeof(roster) IS DISTINCT FROM 'object' THEN RAISE EXCEPTION 'Unknown transcript or roster'; END IF;
    SELECT * INTO saved FROM resolution_outputs WHERE meeting_id=mid AND part_id=pid;
    IF FOUND THEN
        IF saved.actions <> candidates OR saved.decisions <> decisions_input THEN RAISE EXCEPTION 'Conflicting resolved output'; END IF;
        RETURN jsonb_build_object('meeting_id', mid, 'part_id', pid, 'duplicate', true);
    END IF;
    IF EXISTS (SELECT 1 FROM actions WHERE meeting_id=mid AND part_id=pid) OR
       EXISTS (SELECT 1 FROM decisions WHERE meeting_id=mid AND part_id=pid) THEN
        RAISE EXCEPTION 'Transcript already has commitments';
    END IF;
    FOR item IN SELECT value FROM jsonb_array_elements(candidates) LOOP
        SELECT * INTO cue FROM cues WHERE meeting_id=mid AND part_id=pid AND cue_id=item->>'cue_id';
        IF NOT FOUND OR item->'quote' IS DISTINCT FROM to_jsonb(cue.original_text) OR
           item->'start_ms' IS DISTINCT FROM to_jsonb(cue.start_ms) OR nullif(btrim(cue.original_text), '') IS NULL OR
           jsonb_typeof(item->'id') IS DISTINCT FROM 'string' OR jsonb_typeof(item->'cue_id') IS DISTINCT FROM 'string' OR
           jsonb_typeof(item->'description') IS DISTINCT FROM 'string' OR
           nullif(btrim(item->>'id'), '') IS NULL OR nullif(btrim(item->>'description'), '') IS NULL OR
           item->>'status' NOT IN ('approved', 'needs_review') OR item->>'status' IS NULL OR
           jsonb_typeof(item->'review_reasons') IS DISTINCT FROM 'array' OR
           jsonb_typeof(item->'evidence_cue_ids') IS DISTINCT FROM 'array' OR
           NOT (item->'evidence_cue_ids' @> jsonb_build_array(item->>'cue_id')) OR
           NOT (item ? 'owner_wording' AND item ? 'deadline_wording' AND item ? 'owner_id' AND item ? 'due_on') OR
           jsonb_typeof(item->'owner_wording') NOT IN ('string', 'null') OR
           jsonb_typeof(item->'deadline_wording') NOT IN ('string', 'null') OR
           jsonb_typeof(item->'owner_id') NOT IN ('string', 'null') OR jsonb_typeof(item->'due_on') NOT IN ('string', 'null') OR
           (item->>'status' = 'needs_review' AND item->'review_reasons' = '[]'::jsonb) OR
           EXISTS (SELECT 1 FROM jsonb_array_elements(item->'review_reasons') r WHERE jsonb_typeof(r) <> 'string' OR nullif(btrim(r #>> '{}'), '') IS NULL) OR
           (item->>'owner_id' IS NOT NULL AND NOT roster ? (item->>'owner_id')) OR
           (item->>'status' = 'approved' AND (item->>'owner_id' IS NULL OR
               nullif(btrim(item->>'assignee_id'), '') IS NULL OR item->'review_reasons' <> '[]'::jsonb)) THEN
            RAISE EXCEPTION 'Invalid resolved action or evidence';
        END IF;
        FOR evidence IN SELECT jsonb_array_elements_text(item->'evidence_cue_ids') LOOP
            IF NOT EXISTS (SELECT 1 FROM cues WHERE meeting_id=mid AND part_id=pid AND cue_id=evidence) THEN
                RAISE EXCEPTION 'Unknown evidence cue';
            END IF;
        END LOOP;
        INSERT INTO actions(meeting_id, part_id, action_id, cue_id, description, owner_id, due_on, status)
        VALUES(mid, pid, item->>'id', item->>'cue_id', item->>'description', item->>'owner_id',
               (item->>'due_on')::date, item->>'status');
    END LOOP;
    FOR item IN SELECT value FROM jsonb_array_elements(decisions_input) LOOP
        SELECT * INTO cue FROM cues WHERE meeting_id=mid AND part_id=pid AND cue_id=item->>'cue_id';
        IF NOT FOUND OR item->'quote' IS DISTINCT FROM to_jsonb(cue.original_text) OR
           item->'start_ms' IS DISTINCT FROM to_jsonb(cue.start_ms) OR nullif(btrim(cue.original_text), '') IS NULL OR
           jsonb_typeof(item->'cue_id') IS DISTINCT FROM 'string' OR jsonb_typeof(item->'text') IS DISTINCT FROM 'string' OR
           nullif(btrim(item->>'text'), '') IS NULL THEN RAISE EXCEPTION 'Invalid decision or evidence'; END IF;
        INSERT INTO decisions(meeting_id, part_id, cue_id, decision_text) VALUES(mid, pid, item->>'cue_id', item->>'text');
    END LOOP;
    INSERT INTO resolution_outputs VALUES(mid, pid, candidates, decisions_input);
    RETURN jsonb_build_object('meeting_id', mid, 'part_id', pid, 'duplicate', false);
END;
$$;
REVOKE ALL ON FUNCTION store_resolution(text, text, jsonb, jsonb) FROM PUBLIC;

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
DECLARE item record; links jsonb; pending integer; awaiting integer; revision integer;
BEGIN
    IF nullif(btrim(team), '') IS NULL OR nullif(btrim(channel), '') IS NULL
       OR jsonb_typeof(users) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Delivery destination and user mapping are required';
    END IF;
    PERFORM 1 FROM meetings WHERE meeting_id = mid FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Unknown meeting'; END IF;
    INSERT INTO integration_meetings(meeting_id, team_id, channel_id) VALUES(mid, team, channel)
        ON CONFLICT DO NOTHING;
    IF NOT EXISTS (SELECT 1 FROM integration_meetings WHERE meeting_id=mid AND team_id=team AND channel_id=channel) THEN
        RAISE EXCEPTION 'Meeting delivery destination cannot be changed';
    END IF;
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
    SELECT count(*) INTO awaiting FROM actions a LEFT JOIN linear_deliveries d USING (meeting_id, part_id, action_id)
     WHERE a.meeting_id = mid AND a.status = 'approved' AND d.status IS DISTINCT FROM 'delivered';
    SELECT coalesce(jsonb_agg(jsonb_build_object('action_id', a.action_id, 'identifier', d.issue_identifier,
               'url', d.issue_url, 'due_on', a.due_on, 'description', a.description,
               'owner', CASE jsonb_typeof(t.fixture_snapshot->'roster'->a.owner_id)
                   WHEN 'string' THEN t.fixture_snapshot->'roster'->>a.owner_id
                   ELSE t.fixture_snapshot->'roster'->a.owner_id->>'name' END)
               ORDER BY a.part_id, c.start_ms, a.action_id), '[]'::jsonb)
      INTO links FROM linear_deliveries d JOIN actions a USING (meeting_id, part_id, action_id)
      JOIN cues c USING (meeting_id, part_id, cue_id) JOIN transcript_parts t USING (meeting_id, part_id)
     WHERE d.meeting_id = mid AND d.status = 'delivered' AND a.status = 'approved';
    IF awaiting = 0 THEN
        revision := request_slack_recap(mid, channel, links, pending);
    END IF;
    RETURN jsonb_build_object('meeting_id', mid, 'links', links, 'pending_reviews', pending,
                              'awaiting_delivery', awaiting, 'recap_revision', revision);
END;
$$;
REVOKE ALL ON FUNCTION sync_delivery(text, text, text, jsonb) FROM PUBLIC;
COMMIT;
