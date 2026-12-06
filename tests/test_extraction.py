import json
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from extraction import build_request, extract, groq_provider, validate_response


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        self.cues = [{"id": "1", "speaker": "Олена", "text": "Я надішлю звіт завтра.", "start_ms": 42},
                     {"id": "2", "speaker": "Ігор", "text": "Можна провести зустріч.", "start_ms": 50},
                     {"id": "3", "speaker": "Олена", "text": "Звітуємо щотижня.", "start_ms": 60}]
        self.response = {"actions": [{"id": "a", "description": "Надіслати звіт", "cue_id": "1", "owner_wording": "Я", "deadline_wording": "завтра", "quote": "вигадана цитата"}],
                         "decisions": [{"cue_id": "3", "text": "Звітуємо щотижня."}]}

    def test_reconstructs_evidence_instead_of_trusting_model_quote(self):
        result = validate_response(json.dumps(self.response), self.cues)
        self.assertEqual(result["actions"][0]["quote"], self.cues[0]["text"])
        self.assertEqual(result["actions"][0]["start_ms"], 42)

    def test_empty_is_valid(self):
        self.assertEqual(validate_response('{"actions": [], "decisions": []}', self.cues), {"actions": [], "decisions": []})

    def test_malformed_or_unknown_evidence_rejected(self):
        with self.assertRaises(ValueError):
            validate_response("not json", self.cues)
        self.response["actions"][0]["cue_id"] = "999"
        with self.assertRaises(ValueError):
            validate_response(json.dumps(self.response), self.cues)

    def test_invalid_shapes_rejected(self):
        for response in ({"actions": [None], "decisions": []}, {"actions": [], "decisions": {}},
                         {"actions": [{"cue_id": "1"}], "decisions": []}):
            with self.subTest(response=response), self.assertRaises(ValueError):
                validate_response(json.dumps(response), self.cues)

    def test_prompt_instructs_distinguishing_suggestions_and_decisions(self):
        request = build_request({"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": {"olena": "Олена"}, "cues": self.cues})
        instructions = request["messages"][0]["content"].lower()
        self.assertIn("suggestion", instructions)
        self.assertIn("decision", instructions)
        self.assertIn("commitment", instructions)
        self.assertIn("json", instructions)

    def test_fixed_response_adapter_validates_before_return(self):
        meeting = {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": {}, "cues": self.cues}
        result = extract(meeting, lambda request: json.dumps(self.response))
        self.assertEqual(result["actions"][0]["quote"], self.cues[0]["text"])
        with self.assertRaises(ValueError):
            extract(meeting, lambda request: "invalid")

    @patch("extraction.urllib.request.urlopen")
    def test_groq_adapter_sends_request_and_returns_model_content(self, urlopen):
        response = {"choices": [{"message": {"content": "{}"}}]}
        urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(response).encode()
        provider = groq_provider("test-key")
        self.assertEqual(provider({"model": "test"}), "{}")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.groq.com/openai/v1/chat/completions")
        self.assertEqual(json.loads(request.data), {"model": "test"})

    @patch("extraction.urllib.request.urlopen")
    def test_groq_adapter_rejects_invalid_envelope(self, urlopen):
        urlopen.return_value.__enter__.return_value.read.return_value = b'{}'
        with self.assertRaises(ValueError):
            groq_provider("test-key")({"model": "test"})


if __name__ == "__main__":
    unittest.main()
