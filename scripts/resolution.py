"""Conservative, fixture-driven owner and date resolution for proposed actions.

This is a pure stage adapter; it does not publish or change persisted records.
Roster values may be names or objects with a name and explicit aliases. The
assignable mapping maps local roster IDs to destination user IDs.
"""
from datetime import date, datetime, timedelta
import re
import unicodedata
from zoneinfo import ZoneInfo


def _normal(value):
    return unicodedata.normalize("NFKC", value).casefold().replace("’", "'").strip()


def _matches(name, roster):
    target = _normal(name)
    matches = []
    for key, entry in roster.items():
        names = [entry] if isinstance(entry, str) else [entry.get("name", "")] + entry.get("aliases", [])
        if any(_normal(value) == target for value in names):
            matches.append(key)
    return matches


def _due(wording, local_date):
    if wording is None or not wording.strip():
        return None, True
    word = _normal(wording)
    word = re.sub(r"^(до|у|в|на)\s+", "", word)
    if word in ("сьогодні", "today"):
        return local_date.isoformat(), True
    if word in ("завтра", "tomorrow"):
        return (local_date + timedelta(days=1)).isoformat(), True
    weekdays = {"понеділка": 0, "понеділок": 0, "вівторка": 1, "вівторок": 1,
                "середи": 2, "середу": 2, "четверга": 3, "четвер": 3,
                "п'ятниці": 4, "п'ятницю": 4, "суботи": 5, "суботу": 5,
                "неділі": 6, "неділю": 6}
    if word in weekdays:
        return (local_date + timedelta(days=(weekdays[word] - local_date.weekday()) % 7)).isoformat(), True
    try:
        return date.fromisoformat(word).isoformat(), True
    except ValueError:
        return None, False


def resolve_actions(meeting, actions, assignable_users):
    """Return candidates with decisions; ambiguous data always needs review.

    An explicit ``supersedes`` ID suppresses an earlier candidate only if the
    link is unambiguous, backward, and the replacement has valid evidence.
    """
    start = datetime.fromisoformat(meeting["started_at"])
    if start.utcoffset() is None:
        raise ValueError("Meeting start must include an offset")
    local_date = start.astimezone(ZoneInfo(meeting["timezone"])).date()
    roster = meeting["roster"]
    cues = {cue["id"]: cue for cue in meeting["cues"]}
    ids = [action["id"] for action in actions]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate action IDs")
    resolved = []
    superseded = set()
    for action in actions:
        result = dict(action)
        reasons = []
        cue = cues.get(action.get("cue_id"))
        previous = action.get("supersedes")
        previous_result = next((item for item in resolved if item["id"] == previous), None)
        if cue is None:
            reasons.append("unknown evidence cue")
        result["quote"] = cue["text"] if cue else None
        result["start_ms"] = cue.get("start_ms") if cue else None
        wording = action.get("owner_wording")
        owner = None
        owner_in_cue = False
        if isinstance(wording, str) and wording.strip():
            first_person = _normal(wording) in ("я", "i")
            owner_in_cue = bool(cue and re.search(r"(?<!\w)" + re.escape(_normal(wording)) + r"(?!\w)", _normal(cue["text"])))
            name = cue.get("speaker", "") if first_person and cue else wording
            matches = _matches(name, roster)
            if len(matches) == 1:
                owner = matches[0]
        inherited_owner = bool(previous_result and previous_result["status"] == "approved" and owner is not None
                               and previous_result["owner_id"] == owner and previous not in superseded)
        if wording and not owner_in_cue and not inherited_owner:
            reasons.append("owner wording absent from evidence")
        if owner is None:
            reasons.append("owner missing or ambiguous")
        if action.get("owner_id") is not None and action["owner_id"] != owner:
            reasons.append("owner conflicts with evidence")
        if owner is not None and not assignable_users.get(owner):
            reasons.append("owner is not assignable")
        due, known = _due(action.get("deadline_wording"), local_date)
        if not known:
            reasons.append("date is ambiguous")
        deadline = action.get("deadline_wording")
        if deadline and (not cue or _normal(deadline) not in _normal(cue["text"])):
            reasons.append("deadline wording absent from evidence")
        if previous is not None:
            earlier = ids[:len(resolved)]
            if previous not in earlier or previous in superseded or cue is None:
                reasons.append("invalid correction")
            else:
                superseded.add(previous)
        result["evidence_cue_ids"] = (previous_result["evidence_cue_ids"] if inherited_owner and not owner_in_cue else []) + ([cue["id"]] if cue else [])
        result.update(owner_id=owner, assignee_id=assignable_users.get(owner), due_on=due,
                      status="needs_review" if reasons else "approved", review_reasons=reasons)
        resolved.append(result)
    return [action for action in resolved if action["id"] not in superseded]
