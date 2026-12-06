"""Merge saved Whisper segments into named-speaker WebVTT and parse it."""
import html
import hashlib
import json
import math
import re


_TIME = re.compile(r"^(\d{2,}):([0-5]\d):([0-5]\d)\.(\d{3})$")


def intake_identity(metadata, tracks):
    """Identify a recording occurrence by start, timezone and track bytes.

    The speaker mapping is deliberately excluded; a changed mapping must be
    handled as a conflict on the persisted occurrence, not a new upload.
    """
    if not tracks:
        raise ValueError("At least one track is required")
    digests = []
    for track in tracks:
        content = track.get("content")
        if not isinstance(content, bytes) or not content:
            raise ValueError("Track content is required")
        digests.append(hashlib.sha256(content).hexdigest())
    source = {"started_at": metadata["started_at"], "timezone": metadata["timezone"], "tracks": sorted(digests)}
    digest = hashlib.sha256(json.dumps(source, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"meeting_id": "recording-" + digest, "part_id": "tracks-" + digest}


def _milliseconds(value):
    match = _TIME.fullmatch(value)
    if not match:
        raise ValueError("Invalid WebVTT timestamp")
    hours, minutes, seconds, millis = map(int, match.groups())
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def _timestamp(value):
    hours, value = divmod(value, 3600000)
    minutes, value = divmod(value, 60000)
    seconds, millis = divmod(value, 1000)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{millis:03}"


def parse_vtt(raw):
    blocks = re.split(r"\n[ \t]*\n", raw.replace("\r\n", "\n").strip())
    if not blocks or blocks[0] != "WEBVTT":
        raise ValueError("Expected WEBVTT header")
    cues, seen = [], set()
    for block in blocks[1:]:
        lines = block.split("\n", 2)
        if len(lines) != 3 or not lines[0].isdigit() or lines[0] in seen:
            raise ValueError("Expected unique numbered cue")
        interval = lines[1].split(" --> ")
        if len(interval) != 2:
            raise ValueError("Invalid cue interval")
        start, end = map(_milliseconds, interval)
        voice = re.fullmatch(r"<v ([^<>]+)>(.+)</v>", lines[2], re.DOTALL)
        if not voice or end <= start:
            raise ValueError("Invalid voice cue")
        seen.add(lines[0])
        cues.append({"id": lines[0], "start_ms": start, "end_ms": end,
                     "speaker": html.unescape(voice[1]), "text": html.unescape(voice[2])})
    return cues


def merge_tracks(tracks, silence_threshold):
    if not 0 <= silence_threshold <= 1 or not tracks:
        raise ValueError("Invalid tracks or threshold")
    segments, dropped = [], 0
    for track_index, track in enumerate(tracks):
        speaker, response = track.get("speaker"), track.get("response")
        if not isinstance(speaker, str) or not speaker.strip() or not isinstance(response, dict) or not isinstance(response.get("segments"), list):
            raise ValueError("Invalid transcription response")
        for index, segment in enumerate(response["segments"]):
            if not isinstance(segment, dict):
                raise ValueError("Invalid transcription segment")
            start, end, probability, content = (segment.get(k) for k in ("start", "end", "no_speech_prob", "text"))
            if any(isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n) for n in (start, end, probability)) or start < 0 or end <= start or not 0 <= probability <= 1 or not isinstance(content, str) or not content.strip():
                raise ValueError("Invalid transcription segment")
            start_ms, end_ms = round(start * 1000), round(end * 1000)
            if end_ms <= start_ms:
                raise ValueError("Segment is shorter than one millisecond")
            if probability > silence_threshold:
                dropped += 1
            else:
                segments.append((start_ms, track_index, index, end_ms, speaker, content.strip()))
    segments.sort(key=lambda x: x[:3])
    blocks = ["WEBVTT"]
    for number, (start, _, _, end, speaker, content) in enumerate(segments, 1):
        blocks.append(f"{number}\n{_timestamp(start)} --> {_timestamp(end)}\n<v {html.escape(speaker)}>{html.escape(content)}</v>")
    return "\n\n".join(blocks) + "\n", dropped
