"""Validate proposed extraction against the stored transcript cues."""
import json


def validate_response(raw, cues):
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid extraction JSON") from exc
    if not isinstance(data, dict) or not all(isinstance(data.get(k), list) for k in ("actions", "decisions")):
        raise ValueError("Expected action and decision arrays")
    cue_map = {cue["id"]: cue for cue in cues}
    if len(cue_map) != len(cues):
        raise ValueError("Duplicate cue IDs")
    output = {"actions": [], "decisions": []}
    seen = set()
    for kind in output:
        for item in data[kind]:
            if not isinstance(item, dict) or not isinstance(item.get("cue_id"), str) or item["cue_id"] not in cue_map:
                raise ValueError("Invalid or unknown evidence cue")
            field = "description" if kind == "actions" else "text"
            if not isinstance(item.get(field), str) or not item[field].strip():
                raise ValueError("Missing extraction text")
            if kind == "actions":
                if not isinstance(item.get("id"), str) or not item["id"] or item["id"] in seen:
                    raise ValueError("Missing or duplicate action ID")
                seen.add(item["id"])
                for name in ("owner_wording", "deadline_wording"):
                    if name not in item or (item[name] is not None and not isinstance(item[name], str)):
                        raise ValueError("Missing or invalid original wording")
            cue = cue_map[item["cue_id"]]
            output[kind].append(dict(item, quote=cue["text"], start_ms=cue["start_ms"]))
    return output
