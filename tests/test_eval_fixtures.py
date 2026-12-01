"""Перевірки оцінювальних зустрічей і їхніх еталонних міток (issue #16).

Запуск: python3 -m unittest discover -s tests -p 'test_eval_fixtures.py'
"""
import datetime
import json
from pathlib import Path
import re
import unittest
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ONBOARDING = ROOT / "fixtures" / "onboarding"
EVAL = ROOT / "fixtures" / "eval"
LABELS = ROOT / "fixtures" / "eval_labels"

# Очікувані зустрічі: шість для розробки, шість відкладених (held-out).
SPLITS = {
    "dev": ["D01", "D02", "D03", "D04", "D05", "D06"],
    "heldout": ["H01", "H02", "H03", "H04", "H05", "H06"],
}

# У вхідній теці зустрічі можуть бути лише ці два файли.
INPUT_FILES = {"meeting.vtt", "meeting.json"}

# Поля метаданих з еталонного meeting.json. Поля з відповідями
# (actions, decisions) у вхідні дані моделі не потрапляють.
METADATA_KEYS = {"version", "meeting_id", "started_at", "timezone", "part_id", "roster"}

TOPICS = {"sales", "internal_project", "client_service"}
LANGUAGES = {"uk", "en"}
EDGE_CASES = {"aliases", "suggestion", "refusal", "changed_deadline",
              "ambiguous_owner", "decision_only"}
NON_COMMITMENT_KINDS = {"suggestion", "refusal"}
LABEL_KEYS = {"meeting_id", "split", "topic", "language", "edge_cases",
              "commitments", "non_commitments", "decisions"}
COMMITMENT_KEYS = {"action", "owner", "due_on", "cue_id", "quote"}
# Необов'язкові поля зобов'язання:
#   owner_alias  — як власника назвали в цитаті, якщо не ім'ям з roster ("Катю", "Liz");
#   changed_from — попередній дедлайн: {"due_on", "cue_id", "quote"}.
OPTIONAL_COMMITMENT_KEYS = {"owner_alias", "changed_from"}
CHANGED_FROM_KEYS = {"due_on", "cue_id", "quote"}

CYRILLIC = re.compile(r"[А-Яа-яІіЇїЄєҐґ]")


def parse_vtt(path):
    """Розбирає WebVTT так само, як scripts/fixture.py, і повертає список реплік."""
    header, *blocks = path.read_text(encoding="utf-8").strip().split("\n\n")
    if header != "WEBVTT":
        raise ValueError(f"{path}: очікувався заголовок WEBVTT")
    cues = []
    for block in blocks:
        cue_id, interval, content = block.split("\n", 2)
        start, end = interval.split(" --> ")
        voice = re.fullmatch(r"<v ([^>]+)>(.+)</v>", content, re.DOTALL)
        if not cue_id.isdigit() or not voice:
            raise ValueError(f"{path}: репліка {cue_id!r} не в еталонному форматі")
        cues.append(dict(id=cue_id, start=start, end=end, speaker=voice[1], text=voice[2]))
    return cues


def milliseconds(timestamp):
    hours, minutes, seconds, millis = map(int, re.split(r"[:.]", timestamp))
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def all_meetings():
    """Пари (split, код зустрічі) для всіх дванадцяти очікуваних зустрічей."""
    return [(split, code) for split, codes in SPLITS.items() for code in codes]


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_label(split, code):
    return load_json(LABELS / split / f"{code}.json")


def is_iso_date(value):
    try:
        datetime.date.fromisoformat(value)
        return True
    except (TypeError, ValueError):
        return False


class ReferenceParserTest(unittest.TestCase):
    def test_parser_accepts_onboarding_meeting(self):
        # Перевіряємо сам інструмент: еталонна зустріч має розбиратися без помилок.
        cues = parse_vtt(ONBOARDING / "meeting.vtt")
        self.assertEqual(len(cues), 4)


class SetShapeTest(unittest.TestCase):
    def test_twelve_meetings_split_six_and_six(self):
        for split, codes in SPLITS.items():
            folder = EVAL / split
            self.assertTrue(folder.is_dir(), f"немає теки {folder}")
            found = sorted(p.name for p in folder.iterdir() if p.is_dir())
            self.assertEqual(found, codes, f"зустрічі в {split}")

    def test_every_meeting_has_a_label_file(self):
        for split, codes in SPLITS.items():
            folder = LABELS / split
            self.assertTrue(folder.is_dir(), f"немає теки {folder}")
            found = sorted(p.stem for p in folder.glob("*.json"))
            self.assertEqual(found, codes, f"мітки в {split}")

    def test_at_least_six_ukrainian_meetings(self):
        ukrainian = [code for split, code in all_meetings()
                     if load_label(split, code)["language"] == "uk"]
        self.assertGreaterEqual(len(ukrainian), 6)

    def test_heldout_has_at_least_twenty_commitments(self):
        total = sum(len(load_label("heldout", code)["commitments"])
                    for code in SPLITS["heldout"])
        self.assertGreaterEqual(total, 20)

    def test_every_edge_case_is_covered(self):
        covered = set()
        for split, code in all_meetings():
            covered.update(load_label(split, code)["edge_cases"])
        self.assertEqual(EDGE_CASES - covered, set(), "непокриті випадки")

    def test_meeting_ids_are_unique(self):
        ids = [load_json(EVAL / split / code / "meeting.json")["meeting_id"]
               for split, code in all_meetings()]
        self.assertEqual(len(ids), len(set(ids)))


class MeetingFormatTest(unittest.TestCase):
    def test_meetings_match_onboarding_format(self):
        reference_keys = set(load_json(ONBOARDING / "meeting.json"))
        self.assertTrue(METADATA_KEYS <= reference_keys)
        for split, code in all_meetings():
            with self.subTest(meeting=code):
                folder = EVAL / split / code
                meta = load_json(folder / "meeting.json")
                self.assertEqual(set(meta), METADATA_KEYS)
                self.assertEqual(meta["version"], 1)
                started = datetime.datetime.fromisoformat(meta["started_at"])
                self.assertIsNotNone(started.tzinfo, "started_at без зсуву UTC")
                ZoneInfo(meta["timezone"])  # кине помилку, якщо зона не IANA
                self.assertTrue(meta["roster"], "порожній roster")

                cues = parse_vtt(folder / "meeting.vtt")
                self.assertTrue(cues, "немає реплік")
                ids = [cue["id"] for cue in cues]
                self.assertEqual(len(ids), len(set(ids)), "повторені id реплік")
                for cue in cues:
                    self.assertLess(milliseconds(cue["start"]), milliseconds(cue["end"]))
                    self.assertIn(cue["speaker"], meta["roster"].values(),
                                  f"мовця {cue['speaker']} немає в roster")

    def test_transcript_language_matches_label(self):
        for split, code in all_meetings():
            with self.subTest(meeting=code):
                text = " ".join(c["text"] for c in parse_vtt(EVAL / split / code / "meeting.vtt"))
                if load_label(split, code)["language"] == "uk":
                    self.assertRegex(text, CYRILLIC)
                else:
                    self.assertNotRegex(text, CYRILLIC)


class LabelTest(unittest.TestCase):
    def test_label_fields(self):
        for split, code in all_meetings():
            with self.subTest(meeting=code):
                label = load_label(split, code)
                meta = load_json(EVAL / split / code / "meeting.json")
                self.assertEqual(set(label), LABEL_KEYS)
                self.assertEqual(label["meeting_id"], meta["meeting_id"])
                self.assertEqual(label["split"], split)
                self.assertIn(label["topic"], TOPICS)
                self.assertIn(label["language"], LANGUAGES)
                self.assertTrue(set(label["edge_cases"]) <= EDGE_CASES)
                for item in label["commitments"]:
                    # Обов'язкові поля є, а зайвими можуть бути лише необов'язкові.
                    self.assertTrue(COMMITMENT_KEYS <= set(item), item)
                    self.assertTrue(set(item) <= COMMITMENT_KEYS | OPTIONAL_COMMITMENT_KEYS, item)
                    self.assertTrue(item["action"])
                    if item["owner"] is not None:
                        self.assertIn(item["owner"], meta["roster"])
                    if item["due_on"] is not None:
                        self.assertTrue(is_iso_date(item["due_on"]), item["due_on"])
                    if "changed_from" in item:
                        self.assertEqual(set(item["changed_from"]), CHANGED_FROM_KEYS)
                    if "owner_alias" in item:
                        self.assertIsNotNone(item["owner"], "псевдонім без власника")
                for item in label["non_commitments"]:
                    self.assertIn(item["kind"], NON_COMMITMENT_KINDS)

    def test_quotes_appear_in_their_cues(self):
        for split, code in all_meetings():
            label = load_label(split, code)
            cues = {c["id"]: c["text"] for c in parse_vtt(EVAL / split / code / "meeting.vtt")}
            # Старі дедлайни (changed_from) теж мають дослівну цитату.
            old_deadlines = [c["changed_from"] for c in label["commitments"] if "changed_from" in c]
            quoted = (label["commitments"] + label["non_commitments"]
                      + label["decisions"] + old_deadlines)
            for item in quoted:
                with self.subTest(meeting=code, cue=item["cue_id"]):
                    self.assertIn(item["cue_id"], cues, "посилання на неіснуючу репліку")
                    self.assertTrue(item["quote"], "порожня цитата")
                    self.assertIn(item["quote"], cues[item["cue_id"]])

    def test_edge_case_tags_are_backed_by_data(self):
        for split, code in all_meetings():
            with self.subTest(meeting=code):
                label = load_label(split, code)
                roster = load_json(EVAL / split / code / "meeting.json")["roster"]
                commitments = label["commitments"]
                kinds = {item["kind"] for item in label["non_commitments"]}
                tags = set(label["edge_cases"])
                if "suggestion" in tags:
                    self.assertIn("suggestion", kinds, "suggestion позначено, але не розмічено")
                if "refusal" in tags:
                    self.assertIn("refusal", kinds, "refusal позначено, але не розмічено")
                if "decision_only" in tags:
                    self.assertEqual(commitments, [])
                    self.assertTrue(label["decisions"])
                if "ambiguous_owner" in tags:
                    self.assertTrue(any(c["owner"] is None for c in commitments))
                if "changed_deadline" in tags:
                    changed = [c for c in commitments if "changed_from" in c]
                    self.assertTrue(changed, "changed_deadline без changed_from")
                    for c in changed:
                        old = c["changed_from"]
                        # І стара, і нова дата — справжні дати, і вони різні.
                        self.assertTrue(is_iso_date(old["due_on"]) and is_iso_date(c["due_on"]))
                        self.assertNotEqual(old["due_on"], c["due_on"])
                        # Стару дату назвали раніше, ніж нову.
                        self.assertLess(int(old["cue_id"]), int(c["cue_id"]))
                if "aliases" in tags:
                    aliased = [c for c in commitments if "owner_alias" in c]
                    self.assertTrue(aliased, "aliases без owner_alias")
                    for c in aliased:
                        # Псевдонім стоїть у цитаті й не збігається з ім'ям з roster.
                        self.assertIn(c["owner_alias"], c["quote"])
                        self.assertNotIn(c["owner_alias"], roster.values())


class SeparationTest(unittest.TestCase):
    def test_no_labels_inside_input_folders(self):
        self.assertTrue(EVAL.is_dir(), f"немає теки {EVAL}")
        allowed_extra = {EVAL / "heldout" / "README.md"}
        for path in EVAL.rglob("*"):
            if path.is_dir() or path in allowed_extra:
                continue
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertIn(path.name, INPUT_FILES, "зайвий файл у вхідних даних")
                self.assertEqual(path.parent.parent.parent, EVAL, "файл не в теці зустрічі")

    def test_heldout_readme_forbids_prompt_tuning(self):
        readme = EVAL / "heldout" / "README.md"
        self.assertTrue(readme.is_file(), f"немає {readme}")
        self.assertIn("prompt tuning", readme.read_text(encoding="utf-8").lower())


if __name__ == "__main__":
    unittest.main()
