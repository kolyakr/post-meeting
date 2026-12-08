BEGIN;
SET LOCAL search_path TO meeting_app;

ALTER TABLE actions DROP CONSTRAINT IF EXISTS actions_status_check;
ALTER TABLE actions ADD CONSTRAINT actions_status_check CHECK (status IN ('approved', 'needs_review', 'dismissed'));

CREATE TABLE IF NOT EXISTS review_chairs (
    user_id text PRIMARY KEY CHECK (user_id <> '')
);
CREATE TABLE IF NOT EXISTS review_versions (
    meeting_id text NOT NULL, part_id text NOT NULL, action_id text NOT NULL,
    version integer NOT NULL DEFAULT 0 CHECK (version >= 0),
    PRIMARY KEY (meeting_id, part_id, action_id),
    FOREIGN KEY (meeting_id, part_id, action_id) REFERENCES actions
);
CREATE TABLE IF NOT EXISTS review_submissions (
    submission_id uuid PRIMARY KEY,
    actor_id text NOT NULL,
    payload jsonb NOT NULL,
    result jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS review_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    meeting_id text NOT NULL, part_id text NOT NULL, action_id text NOT NULL,
    actor_id text NOT NULL,
    submission_id uuid NOT NULL UNIQUE REFERENCES review_submissions,
    changed_at timestamptz NOT NULL DEFAULT now(),
    before_state jsonb NOT NULL,
    after_state jsonb NOT NULL
);

CREATE OR REPLACE FUNCTION get_review(mid text, pid text, aid text, actor text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE item jsonb; resolved_reason text; supporting jsonb;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM review_chairs WHERE user_id = actor) THEN
        RAISE EXCEPTION 'Chair access required';
    END IF;
    SELECT jsonb_build_object(
        'meeting_id', a.meeting_id, 'part_id', a.part_id, 'action_id', a.action_id,
        'description', a.description, 'owner_id', a.owner_id, 'due_on', a.due_on, 'status', a.status,
        'cue_id', a.cue_id, 'quote', c.original_text, 'start_ms', c.start_ms,
        'roster', t.fixture_snapshot->'roster',
        'reason', CASE WHEN a.owner_id IS NULL THEN 'owner_missing' ELSE 'needs_review' END,
        'version', COALESCE(v.version, 0)) INTO item
      FROM actions a JOIN cues c USING (meeting_id, part_id, cue_id)
      JOIN transcript_parts t USING (meeting_id, part_id)
      LEFT JOIN review_versions v USING (meeting_id, part_id, action_id)
     WHERE a.meeting_id = mid AND a.part_id = pid AND a.action_id = aid;
    IF item IS NULL THEN RAISE EXCEPTION 'Review item not found'; END IF;
    -- The integration migration stores the resolver's original reasons.
    -- The standalone replay has no such table and keeps its generic reason.
    IF to_regclass('meeting_app.resolution_outputs') IS NOT NULL THEN
        EXECUTE $query$
          SELECT string_agg(reason.value, '; ' ORDER BY reason.ordinality)
          FROM meeting_app.resolution_outputs o
          CROSS JOIN LATERAL jsonb_array_elements(o.actions) AS action(value)
          CROSS JOIN LATERAL jsonb_array_elements_text(
              CASE WHEN jsonb_typeof(action.value->'review_reasons') = 'array'
                   THEN action.value->'review_reasons' ELSE '[]'::jsonb END
          ) WITH ORDINALITY AS reason(value, ordinality)
          WHERE o.meeting_id = $1 AND o.part_id = $2 AND action.value->>'id' = $3
        $query$ INTO resolved_reason USING mid, pid, aid;
        IF nullif(btrim(resolved_reason), '') IS NOT NULL THEN
            item := jsonb_set(item, '{reason}', to_jsonb(resolved_reason));
        END IF;
        EXECUTE $query$
          SELECT coalesce(jsonb_agg(jsonb_build_object('cue_id', c.cue_id,
                    'quote', c.original_text, 'start_ms', c.start_ms) ORDER BY ref.ordinality), '[]'::jsonb)
          FROM meeting_app.resolution_outputs o
          CROSS JOIN LATERAL jsonb_array_elements(o.actions) AS action(value)
          CROSS JOIN LATERAL jsonb_array_elements_text(
              CASE WHEN jsonb_typeof(action.value->'evidence_cue_ids') = 'array'
                   THEN action.value->'evidence_cue_ids' ELSE '[]'::jsonb END
          ) WITH ORDINALITY AS ref(cue_id, ordinality)
          JOIN meeting_app.cues c ON c.meeting_id=o.meeting_id AND c.part_id=o.part_id AND c.cue_id=ref.cue_id
          WHERE o.meeting_id=$1 AND o.part_id=$2 AND action.value->>'id'=$3
        $query$ INTO supporting USING mid, pid, aid;
        IF supporting <> '[]'::jsonb THEN
            item := jsonb_set(item, '{supporting_evidence}', supporting);
        END IF;
    END IF;
    RETURN item;
END;
$$;

CREATE OR REPLACE FUNCTION submit_review(mid text, pid text, aid text, actor text, submission uuid,
    expected_version integer, decision text, edited_description text, owner text, due date) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = meeting_app, pg_temp AS $$
DECLARE request jsonb; prior review_submissions%ROWTYPE; old_item jsonb; new_item jsonb;
        current_version integer; roster jsonb; current_status text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM review_chairs WHERE user_id = actor) THEN
        RAISE EXCEPTION 'Chair access required';
    END IF;
    IF submission IS NULL OR expected_version IS NULL OR expected_version < 0 OR decision IS NULL OR decision NOT IN ('approve', 'dismiss')
       OR nullif(btrim(edited_description), '') IS NULL THEN
        RAISE EXCEPTION 'Invalid review submission';
    END IF;
    request := jsonb_build_object('meeting_id', mid, 'part_id', pid, 'action_id', aid,
        'version', expected_version, 'decision', decision, 'description', edited_description, 'owner_id', owner, 'due_on', due);
    SELECT * INTO prior FROM review_submissions WHERE submission_id = submission;
    IF FOUND THEN
        IF prior.actor_id <> actor OR prior.payload <> request THEN RAISE EXCEPTION 'Submission ID conflict'; END IF;
        RETURN prior.result;
    END IF;
    SELECT a.status, t.fixture_snapshot->'roster' INTO current_status, roster
      FROM actions a JOIN transcript_parts t USING (meeting_id, part_id)
     WHERE a.meeting_id = mid AND a.part_id = pid AND a.action_id = aid FOR UPDATE OF a;
    IF NOT FOUND THEN RAISE EXCEPTION 'Review item not found'; END IF;
    INSERT INTO review_versions(meeting_id, part_id, action_id) VALUES(mid, pid, aid) ON CONFLICT DO NOTHING;
    SELECT version INTO STRICT current_version FROM review_versions
     WHERE meeting_id = mid AND part_id = pid AND action_id = aid FOR UPDATE;
    SELECT * INTO prior FROM review_submissions WHERE submission_id = submission;
    IF FOUND THEN
        IF prior.actor_id <> actor OR prior.payload <> request THEN RAISE EXCEPTION 'Submission ID conflict'; END IF;
        RETURN prior.result;
    END IF;
    IF current_version <> expected_version THEN RAISE EXCEPTION 'Stale review submission'; END IF;
    IF current_status <> 'needs_review' THEN RAISE EXCEPTION 'Item is not pending review'; END IF;
    IF NOT EXISTS (SELECT 1 FROM cues c JOIN actions a USING (meeting_id, part_id, cue_id)
        WHERE a.meeting_id = mid AND a.part_id = pid AND a.action_id = aid AND btrim(c.original_text) <> '') THEN
        RAISE EXCEPTION 'Missing source evidence';
    END IF;
    IF decision = 'approve' AND (owner IS NULL OR jsonb_typeof(roster) IS DISTINCT FROM 'object' OR NOT roster ? owner) THEN
        RAISE EXCEPTION 'Owner is not in the roster';
    END IF;
    old_item := get_review(mid, pid, aid, actor);
    UPDATE actions SET description = edited_description,
        owner_id = CASE WHEN decision = 'approve' THEN owner ELSE NULL END,
        due_on = CASE WHEN decision = 'approve' THEN due ELSE NULL END,
        status = CASE WHEN decision = 'approve' THEN 'approved' ELSE 'dismissed' END
     WHERE meeting_id = mid AND part_id = pid AND action_id = aid;
    UPDATE review_versions SET version = version + 1 WHERE meeting_id = mid AND part_id = pid AND action_id = aid;
    new_item := get_review(mid, pid, aid, actor);
    INSERT INTO review_submissions(submission_id, actor_id, payload, result) VALUES (submission, actor, request, new_item);
    INSERT INTO review_audit(meeting_id, part_id, action_id, actor_id, submission_id, before_state, after_state)
        VALUES (mid, pid, aid, actor, submission, old_item, new_item);
    RETURN new_item;
END;
$$;
REVOKE ALL ON FUNCTION get_review(text, text, text, text),
    submit_review(text, text, text, text, uuid, integer, text, text, text, date) FROM PUBLIC;
COMMIT;
