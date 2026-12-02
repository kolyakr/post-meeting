"""Build the v1 reference payload from its authored VTT and fixed extraction."""
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "fixtures" / "onboarding"


def milliseconds(timestamp):
    hours, minutes, seconds, millis = map(int, re.split(r"[:.]", timestamp))
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def reference_payload():
    payload = json.loads((SAMPLE / "meeting.json").read_text(encoding="utf-8"))
    header, *blocks = (SAMPLE / "meeting.vtt").read_text(encoding="utf-8").strip().split("\n\n")
    if header != "WEBVTT":
        raise ValueError("Expected WEBVTT header")
    cues = []
    for block in blocks:
        cue_id, interval, content = block.split("\n", 2)
        start, end = interval.split(" --> ")
        voice = re.fullmatch(r"<v ([^>]+)>(.+)</v>", content, re.DOTALL)
        if not voice:
            raise ValueError(f"Expected a named voice in reference cue {cue_id}")
        cues.append(dict(id=cue_id, start_ms=milliseconds(start), end_ms=milliseconds(end),
                         speaker=voice[1], text=voice[2]))
    ids = {cue["id"] for cue in cues}
    if len(ids) != len(cues) or any(x["cue_id"] not in ids for x in payload["actions"] + payload["decisions"]):
        raise ValueError("Duplicate or unresolved reference cue")
    if any(a["owner_id"] is not None and a["owner_id"] not in payload["roster"] for a in payload["actions"]):
        raise ValueError("Unresolved roster ID")
    return dict(payload, cues=cues)
