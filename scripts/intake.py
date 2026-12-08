"""Merge saved Whisper segments into named-speaker WebVTT and parse it."""
import html
import hashlib
import json
import math
import re
import base64
from datetime import datetime
import secrets
import subprocess
import urllib.request
from zoneinfo import ZoneInfo


_TIME = re.compile(r"^(\d{2,}):([0-5]\d):([0-5]\d)\.(\d{3})$")


def convert_to_flac(content):
    """Convert a track to 16 kHz mono FLAC without writing audio to disk."""
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
         "-ar", "16000", "-ac", "1", "-c:a", "flac", "-f", "flac", "pipe:1"],
        input=content, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=300,
    )
    return result.stdout


def groq_transcriber(api_key, timeout=120):
    if not api_key:
        raise ValueError("Groq API key is required")

    def send(content):
        boundary = "postmeeting-" + secrets.token_hex(16)
        parts = []
        for name, value in (("model", "whisper-large-v3"), ("response_format", "verbose_json"),
                            ("timestamp_granularities[]", "segment"), ("language", "uk")):
            parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n').encode())
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="track.flac"\r\n'
                      'Content-Type: audio/flac\r\n\r\n').encode() + content + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        request = urllib.request.Request("https://api.groq.com/openai/v1/audio/transcriptions",
            data=b"".join(parts), headers={"Authorization": "Bearer " + api_key,
                                           "User-Agent": "post-meeting/1.0",
                                           "Content-Type": "multipart/form-data; boundary=" + boundary})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            try:
                result = json.loads(response.read())
            except (ValueError, UnicodeError) as exc:
                raise ValueError("Invalid transcription JSON") from exc
        if not isinstance(result, dict) or not isinstance(result.get("segments"), list):
            raise ValueError("Invalid transcription response")
        return result
    return send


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


def process_recording(metadata, tracks, persist, convert, transcribe, record_error, upload_limit, silence_threshold):
    """Persist the upload, then produce cues or record a failure and stop.

    Callbacks form the boundary for the database, converter and provider. No
    downstream work is invoked here. A failed persistence raises immediately;
    conversion and provider failures are recorded against the accepted upload.
    """
    try:
        start = datetime.fromisoformat(metadata["started_at"])
        if start.utcoffset() is None:
            raise ValueError("Start time requires a UTC offset")
        ZoneInfo(metadata["timezone"])
        roster = metadata["roster"]
        if not isinstance(roster, dict) or not tracks or not isinstance(upload_limit, int) or upload_limit <= 0:
            raise ValueError("Invalid recording metadata")
        for track in tracks:
            if track.get("speaker") != "unknown" and track.get("speaker") not in roster:
                raise ValueError("Track must map to a roster ID or unknown")
        identity = intake_identity(metadata, tracks)
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid recording metadata") from exc
    ordered = sorted(tracks, key=lambda t: (hashlib.sha256(t["content"]).digest(), t["speaker"]))
    upload = dict(metadata, **identity, tracks=[{"speaker": track["speaker"],
                   "data": base64.b64encode(track["content"]).decode("ascii")} for track in ordered])
    accepted = persist(upload)
    if isinstance(accepted, dict) and accepted.get("duplicate") and accepted.get("result") is not None:
        return accepted["result"]
    stage = "conversion_failed"
    try:
        merged_tracks = []
        for track in ordered:
            converted = convert(track["content"])
            if not isinstance(converted, bytes) or not converted:
                raise ValueError("Conversion did not produce audio")
            if len(converted) > upload_limit:
                stage = "upload_limit_exceeded"
                raise ValueError("Converted track exceeds upload limit")
            stage = "transcription_failed"
            response = transcribe(converted)
            label = "unknown" if track["speaker"] == "unknown" else roster[track["speaker"]]
            merged_tracks.append({"speaker": label, "response": response})
            stage = "conversion_failed"
        stage = "invalid_transcription"
        vtt, dropped = merge_tracks(merged_tracks, silence_threshold)
        cues = parse_vtt(vtt)
    except Exception as exc:
        record_error(identity, stage)
        raise ValueError("Recording intake failed: " + stage) from exc
    return dict(metadata, **identity, version=1, cues=cues, transcript_vtt=vtt, dropped_segments=dropped)
