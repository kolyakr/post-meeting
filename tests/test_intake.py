import json
import io
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from intake import convert_to_flac, groq_transcriber, intake_identity, merge_tracks, parse_vtt, process_recording, shrink_to_limit
from intake_service import process_request
from replay import query


class IntakeTests(unittest.TestCase):
    def test_reference_fixture(self):
        cues = parse_vtt((ROOT / "fixtures/onboarding/meeting.vtt").read_text(encoding="utf-8"))
        self.assertEqual(len(cues), 4)
        self.assertEqual((cues[0]["id"], cues[0]["start_ms"], cues[0]["speaker"]), ("1", 252000, "Олена"))

    def test_saved_whisper_tracks_merge_and_roundtrip(self):
        tracks = []
        for filename, speaker in (("flyingyukz-16k.json", "Олена"), ("volodkup-16k.json", "unknown")):
            response = json.loads((ROOT / "fixtures/transcription" / filename).read_text(encoding="utf-8"))
            tracks.append({"speaker": speaker, "response": response})
        vtt, dropped = merge_tracks(tracks, 1.0)
        cues = parse_vtt(vtt)
        self.assertTrue(cues)
        self.assertTrue(any(cue["speaker"] == "unknown" for cue in cues))
        self.assertEqual([c["start_ms"] for c in cues], sorted(c["start_ms"] for c in cues))
        self.assertEqual(dropped, 0)

    def test_segment_without_text_counts_as_silence(self):
        segments = [{"start": 1, "end": 2, "text": "Я надішлю акт.", "no_speech_prob": 0.1},
                    {"start": 3, "end": 30, "text": " ", "no_speech_prob": 0.02}]
        vtt, dropped = merge_tracks([{"speaker": "Олена", "response": {"segments": segments}}], 0.6)
        self.assertEqual(([cue["text"] for cue in parse_vtt(vtt)], dropped), (["Я надішлю акт."], 1))

    def test_overlap_order_and_silence(self):
        tracks = [{"speaker": "А", "response": {"segments": [{"start": 1, "end": 2, "text": "один", "no_speech_prob": 0.1}, {"start": 4, "end": 5, "text": "вигадано", "no_speech_prob": 0.9}]}},
                  {"speaker": "unknown", "response": {"segments": [{"start": 1, "end": 3, "text": "два", "no_speech_prob": 0.1}]}}]
        vtt, dropped = merge_tracks(tracks, 0.8)
        cues = parse_vtt(vtt)
        self.assertEqual([c["text"] for c in cues], ["один", "два"])
        self.assertEqual(dropped, 1)

    def test_saved_hallucination_can_be_filtered_by_configured_threshold(self):
        response = json.loads((ROOT / "fixtures/transcription/flyingyukz-16k.json").read_text(encoding="utf-8"))
        vtt, dropped = merge_tracks([{"speaker": "А", "response": response}], 0.03)
        self.assertGreater(dropped, 0)
        self.assertNotIn("Дякую за перегляд", vtt)

    def test_invalid_responses_are_rejected(self):
        for response in ({}, {"segments": "bad"}, {"segments": [{"start": 2, "end": 1, "text": "x", "no_speech_prob": 0.1}]}):
            with self.subTest(response=response), self.assertRaises(ValueError):
                merge_tracks([{"speaker": "unknown", "response": response}], 0.8)

    def test_identity_is_stable_and_tracks_are_order_independent(self):
        metadata = {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv"}
        tracks = [{"speaker": "olena", "content": b"one"}, {"speaker": "unknown", "content": b"two"}]
        first = intake_identity(metadata, tracks)
        self.assertEqual(first, intake_identity(metadata, list(reversed(tracks))))
        self.assertNotEqual(first, intake_identity(metadata, [tracks[0], {"speaker": "unknown", "content": b"other"}]))

    def test_identity_rejects_empty_tracks(self):
        with self.assertRaises(ValueError):
            intake_identity({"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv"}, [])

    def test_upload_is_stored_once_and_conflicting_mapping_rejected(self):
        try:
            query("SELECT 1;")
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("requires local database")
        payload = {"meeting_id": "intake-test-" + uuid.uuid4().hex, "part_id": "part-1",
                   "started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv",
                   "tracks": [{"speaker": "olena", "data": "b25l"}]}
        def save(value):
            return query("SELECT meeting_app.accept_upload(:'payload'::jsonb);", "-v", "payload=" + json.dumps(value))
        self.assertEqual(json.loads(save(payload))["duplicate"], False)
        self.assertEqual(json.loads(save(payload))["duplicate"], True)
        changed = dict(payload, tracks=[{"speaker": "unknown", "data": "b25l"}])
        with self.assertRaises(subprocess.CalledProcessError):
            save(changed)
        with self.assertRaises(subprocess.CalledProcessError):
            query("SELECT payload FROM meeting_app.intake_uploads LIMIT 1;")
        no_offset = dict(payload, meeting_id=payload["meeting_id"] + "-2", started_at="2026-11-23T10:00:00")
        with self.assertRaises(subprocess.CalledProcessError):
            save(no_offset)

    def test_recorded_intake_error_is_visible_without_audio(self):
        try:
            query("SELECT 1;")
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("requires local database")
        meeting_id = "intake-error-" + uuid.uuid4().hex
        payload = {"meeting_id": meeting_id, "part_id": "part-1", "started_at": "2026-11-23T10:00:00+02:00",
                   "timezone": "Europe/Kyiv", "tracks": [{"speaker": "unknown", "data": "b25l"}]}
        query("SELECT meeting_app.accept_upload(:'p'::jsonb);", "-v", "p=" + json.dumps(payload))
        result = query("SELECT meeting_app.record_intake_error(:'m', 'part-1', 'transcription_failed');", "-v", "m=" + meeting_id)
        status = json.loads(result)
        self.assertEqual((status["status"], status["error_code"]), ("failed", "transcription_failed"))
        self.assertNotIn("tracks", status)
        reread = json.loads(query("SELECT meeting_app.accept_upload(:'p'::jsonb);", "-v", "p=" + json.dumps(payload)))
        self.assertEqual((reread["status"], reread["error_code"]), ("failed", "transcription_failed"))

    def test_completed_intake_stores_cues_and_dropped_count(self):
        try:
            query("SELECT 1;")
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("requires local database")
        meeting_id = "intake-complete-" + uuid.uuid4().hex
        payload = {"meeting_id": meeting_id, "part_id": "part-1", "started_at": "2026-11-23T10:00:00+02:00",
                   "timezone": "Europe/Kyiv", "tracks": [{"speaker": "unknown", "data": "b25l"}]}
        query("SELECT meeting_app.accept_upload(:'p'::jsonb);", "-v", "p=" + json.dumps(payload))
        result = {"meeting_id": meeting_id, "part_id": "part-1", "cues": [], "dropped_segments": 2}
        saved = query("SELECT meeting_app.complete_intake(:'r'::jsonb);", "-v", "r=" + json.dumps(result))
        self.assertEqual(json.loads(saved)["dropped_segments"], 2)
        with self.assertRaises(subprocess.CalledProcessError):
            query("SELECT meeting_app.record_intake_error(:'m', 'part-1', 'conversion_failed');", "-v", "m=" + meeting_id)
        accepted = json.loads(query("SELECT meeting_app.accept_upload(:'p'::jsonb);", "-v", "p=" + json.dumps(payload)))
        self.assertEqual(accepted["result"], result)

    def test_recording_persists_before_transcription_and_returns_shared_payload(self):
        events = []
        metadata = {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": {"olena": "Олена"}}
        tracks = [{"speaker": "olena", "content": b"audio"}, {"speaker": "unknown", "content": b"other"}]
        def persist(payload):
            events.append(("persist", payload))
        def convert(content):
            events.append(("convert", content))
            return b"flac"
        def transcribe(content):
            events.append(("transcribe", content))
            return {"segments": [{"start": 1, "end": 2, "text": "Текст", "no_speech_prob": 0.1}]}
        def record_error(identity, code):
            self.fail("Unexpected error: " + code)
        result = process_recording(metadata, tracks, persist, convert, transcribe, record_error, 100, 0.5)
        self.assertEqual(events[0][0], "persist")
        self.assertTrue(all(event[0] != "transcribe" for event in events[:1]))
        self.assertEqual(result["version"], 1)
        self.assertEqual([cue["speaker"] for cue in result["cues"]], ["Олена", "unknown"])
        self.assertEqual(result["dropped_segments"], 0)

    def test_completed_duplicate_reuses_saved_result_without_transcription(self):
        metadata = {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": {"olena": "Олена"}}
        tracks = [{"speaker": "olena", "content": b"audio"}]
        cached = {"meeting_id": "cached", "part_id": "cached-part", "cues": [], "dropped_segments": 0}
        result = process_recording(metadata, tracks, lambda _: {"duplicate": True, "result": cached},
            lambda _: self.fail("duplicate converted"), lambda _: self.fail("duplicate transcribed"),
            lambda *_: self.fail("unexpected error"), 100, 0.5)
        self.assertEqual(result, cached)

    def test_failed_or_oversized_track_records_error_and_stops(self):
        metadata = {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": {"olena": "Олена"}}
        tracks = [{"speaker": "olena", "content": b"audio"}]
        for convert, transcribe in ((lambda _: b"too large", lambda _: self.fail("oversized track was sent")),
                                    (lambda _: b"ok", lambda _: {"segments": "invalid"}),
                                    (lambda _: b"ok", lambda _: (_ for _ in ()).throw(RuntimeError("provider")))):
            errors = []
            with self.subTest(convert=convert, transcribe=transcribe), self.assertRaises(ValueError):
                process_recording(metadata, tracks, lambda _: None, convert, transcribe,
                                  lambda identity, code: errors.append(code), 2, 0.5)
            self.assertEqual(len(errors), 1)

    def test_unknown_mapping_never_uses_track_name(self):
        metadata = {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": {"olena": "Олена"}}
        with self.assertRaises(ValueError):
            process_recording(metadata, [{"speaker": "unrecognized-name", "content": b"audio"}], lambda _: None,
                              lambda x: x, lambda _: {}, lambda *_: None, 100, 0.5)

    def test_long_recording_is_compressed_to_fit_the_upload_limit(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("requires ffmpeg")
        noise = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anoisesrc=d=60:r=16000",
                                "-c:a", "flac", "-f", "flac", "pipe:1"], stdout=subprocess.PIPE, check=True).stdout
        sent = []
        metadata = {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": {}}

        def run(limit, shrink):
            errors = []
            try:
                process_recording(metadata, [{"speaker": "unknown", "content": b"a"}], lambda _: None, lambda _: noise,
                                  lambda content: sent.append(content) or {"segments": []},
                                  lambda _, reason: errors.append(reason), limit, 0.6, None, shrink)
            except ValueError:
                pass
            return errors
        self.assertGreater(len(noise), 600000)
        self.assertNotIn("upload_limit_exceeded", run(600000, shrink_to_limit))
        self.assertTrue(sent[0].startswith(b"OggS") and len(sent[0]) <= 600000)
        self.assertEqual(run(600000, None), ["upload_limit_exceeded"])
        self.assertEqual(run(50000, shrink_to_limit), ["upload_limit_exceeded"])
        self.assertEqual(len(sent), 1)

    def test_real_ffmpeg_converts_synthetic_wav(self):
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(8000)
            audio.writeframes(b"\0\0" * 800)
        self.assertTrue(convert_to_flac(buffer.getvalue()).startswith(b"fLaC"))

    @patch("intake.urllib.request.urlopen")
    def test_groq_transcription_request_uses_segment_timestamps_and_ukrainian(self, urlopen):
        urlopen.return_value.__enter__.return_value.read.return_value = b'{"segments": []}'
        self.assertEqual(groq_transcriber("test-key")(b"fLaC"), {"segments": []})
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.groq.com/openai/v1/audio/transcriptions")
        for item in (b"whisper-large-v3", b"verbose_json", b"timestamp_granularities[]", b"segment", b"uk"):
            self.assertIn(item, request.data)

    def test_service_request_decodes_upload_and_persists_before_processing(self):
        request = {"metadata": {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": {"olena": "Олена"}},
                   "tracks": [{"speaker": "olena", "data": "YXVkaW8="}]}
        persisted = []
        response = process_request(request, persisted.append, lambda x: x,
                                   lambda _: {"segments": [{"start": 0, "end": 1, "text": "тест", "no_speech_prob": 0.1}]},
                                   lambda *_: None, 100, 0.5)
        self.assertEqual(persisted[0]["tracks"][0]["data"], "YXVkaW8=")
        self.assertEqual(response["cues"][0]["speaker"], "Олена")

    def test_service_rejects_malformed_base64_without_persisting(self):
        with self.assertRaises(ValueError):
            process_request({"metadata": {}, "tracks": [{"speaker": "unknown", "data": "!!"}]},
                            lambda _: self.fail("Unexpected persistence"), None, None, None, 100, 0.5)

    def test_intake_workflow_export_is_current_and_has_authenticated_form(self):
        subprocess.run([sys.executable, str(ROOT / "n8n/build_intake.py"), "--check"], check=True)
        workflow = json.loads((ROOT / "n8n/workflows/recording-intake.json").read_text(encoding="utf-8"))
        form = next(n for n in workflow["nodes"] if n["type"] == "n8n-nodes-base.formTrigger")
        self.assertEqual(form["parameters"]["authentication"], "n8nUserAuth")
        file_fields = [f for f in form["parameters"]["formFields"]["values"] if f.get("fieldType") == "file"]
        self.assertTrue(file_fields[0]["multipleFiles"])
        self.assertIn("saveDataSuccessExecution", workflow["settings"])

    def test_clean_setup_leaves_provider_credentials_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            (root / "scripts/setup.py").write_text((ROOT / "scripts/setup.py").read_text(encoding="utf-8"), encoding="utf-8")
            (root / ".env.example").write_text((ROOT / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
            subprocess.run([sys.executable, str(root / "scripts/setup.py")], check=True, capture_output=True)
            values = dict(line.split("=", 1) for line in (root / ".env").read_text().splitlines())
            self.assertTrue(values["POSTGRES_PASSWORD"])
            for key in ("GROQ_API_KEY", "LINEAR_API_KEY", "SLACK_BOT_TOKEN"):
                self.assertEqual(values[key], "")
            self.assertEqual(values["NO_SPEECH_THRESHOLD"], "0.6")
            self.assertEqual(values["GROQ_UPLOAD_LIMIT_BYTES"], "25000000")


if __name__ == "__main__":
    unittest.main()
