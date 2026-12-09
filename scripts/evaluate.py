"""Score saved, pre-review n8n output against the labeled evaluation meetings.

Save --freeze before running the workflow. The input JSON contains that object
as "freeze", a "meetings" object keyed by fixture code and, for held-out, a
"timing_pairs" object keyed by three of those codes.

Each meeting entry contains meeting_id, part_id, the actual n8n execution_id,
and the original actions array from meeting_app.resolution_outputs. Add
verified_users (roster ID to verified sandbox assignee ID) and matches (each
prediction ID to its adjudicated gold cue ID, or null for a false prediction).
Adjudicate task meaning independently of detected owner, date and cited cue.
Map all duplicates to the same gold cue. The first match in snapshot order
supplies the owner and date scores. A correctly absent owner or date counts.

For every timing pair, record order (the two mode names in chronological
order), manual and automated. Each mode has operator, familiarity,
elapsed_seconds and active_chair_seconds. Manual includes tuned_prompt: false.
Automated includes the execution_id from the corresponding meeting entry.
Use --skip-timing for a partial report when the manual baseline was skipped.
"""
import argparse
from collections import Counter
from hashlib import sha256
import json
import math
from pathlib import Path

from extraction import PROMPT
from intake import parse_vtt


ROOT = Path(__file__).resolve().parents[1]
SPLITS = {"held-out": "heldout", "dev": "dev"}
COUNTS = ("tp", "fp", "fn", "owner_correct", "date_correct", "auto_assigned", "auto_verified")
MODES = ("manual", "automated")
TIMES = ("elapsed_seconds", "active_chair_seconds")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def freeze(split):
    directory = SPLITS[split]
    paths = [
        *sorted(ROOT.glob("n8n/workflows/*.json")),
        *sorted(ROOT.glob("db/migrations/*.sql")),
        *sorted(ROOT.glob(f"fixtures/eval/{directory}/*/meeting.*")),
        *sorted(ROOT.glob(f"fixtures/eval_labels/{directory}/*.json")),
        ROOT / "compose.yaml",
        ROOT / "scripts/resolution.py",
        ROOT / "scripts/resolution_service.py",
    ]
    hashes = {str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in paths}
    hashes["prompt"] = sha256(PROMPT.encode("utf-8")).hexdigest()
    return {"split": split, "sha256": hashes}


def transcript(directory):
    meeting = read_json(directory / "meeting.json")
    return dict(meeting, cues=parse_vtt((directory / "meeting.vtt").read_text(encoding="utf-8")))


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def assignment_errors(action, expected, cues, roster, verified_users):
    owner = action["owner_id"]
    assignee = action.get("assignee_id")
    problems = []
    if (expected is None or owner is None or owner != expected["owner"] or owner not in roster
            or not nonempty(assignee) or verified_users.get(owner) != assignee
            or list(verified_users.values()).count(assignee) != 1):
        problems.append("Owner or destination user could not be verified")
    cue = cues.get(action["cue_id"])
    cited = action["evidence_cue_ids"]
    if (cue is None or action["quote"] != cue["text"] or action["start_ms"] != cue["start_ms"]
            or action["cue_id"] not in cited or any(cue_id not in cues for cue_id in cited)
            or expected is None or expected["cue_id"] not in cited):
        problems.append("Citation or supporting transcript cue could not be verified")
    return problems


def score_meeting(meeting, commitments, actions, matches, verified_users):
    """Match task meaning once per gold cue, then score owner, date and evidence."""
    gold = {item["cue_id"]: item for item in commitments}
    cues = {cue["id"]: cue for cue in meeting["cues"]}
    if len(gold) != len(commitments) or not gold.keys() <= cues.keys():
        raise ValueError("Gold labels must have distinct, valid transcript cues")
    action_ids = {action["id"] for action in actions}
    if len(action_ids) != len(actions) or not all(map(nonempty, action_ids)):
        raise ValueError("Resolution snapshot must have distinct, nonempty action IDs")
    if set(matches) != action_ids or any(cue_id is not None and cue_id not in gold
                                          for cue_id in matches.values()):
        raise ValueError("Provide adjudication for every action using a gold cue ID or null")
    if not isinstance(verified_users, dict) or not set(verified_users) <= meeting["roster"].keys() or not all(
        nonempty(user) for user in verified_users.values()
    ):
        raise ValueError("Verified destination mapping must use fixture roster IDs and nonempty user IDs")

    counts = dict.fromkeys(COUNTS, 0)
    errors = []
    assignments = []
    matched = set()
    for action in actions:
        if action["status"] not in ("approved", "needs_review"):
            raise ValueError("Expected original resolution status approved or needs_review")
        expected = gold.get(matches[action["id"]])
        example = {"action_id": action["id"], "description": action["description"],
                   "cue_id": action["cue_id"], "quote": action["quote"],
                   "label_cue_id": matches[action["id"]]}
        if expected is None or expected["cue_id"] in matched:
            counts["fp"] += 1
            errors.append(dict(example, kind="duplicate" if expected else "unmatched"))
        else:
            matched.add(expected["cue_id"])
            counts["tp"] += 1
            for kind, observed, target in (("owner", "owner_id", "owner"), ("date", "due_on", "due_on")):
                if action[observed] == expected[target]:
                    counts[f"{kind}_correct"] += 1
                else:
                    errors.append(dict(example, kind=kind, actual=action[observed], expected=expected[target]))

        if action["status"] == "approved":
            problems = assignment_errors(action, expected, cues, meeting["roster"], verified_users)
            counts["auto_assigned"] += 1
            counts["auto_verified"] += not problems
            assignments.append(dict(example, owner_id=action["owner_id"], verified=not problems, problems=problems))
            if problems:
                errors.append(dict(example, kind="automatic_assignment", problems=problems))

    missed = [item for item in commitments if item["cue_id"] not in matched]
    counts["fn"] = len(missed)
    return {"meeting_id": meeting["meeting_id"], "counts": counts,
            "errors": errors, "missed_actions": missed, "automatic_assignments": assignments}


def summarize(meetings):
    counts = Counter(dict.fromkeys(COUNTS, 0))
    for meeting in meetings:
        counts.update(meeting["counts"])
    tp = counts["tp"]
    predicted = tp + counts["fp"]
    labeled = tp + counts["fn"]
    return {
        "counts": dict(counts), "precision": tp / predicted if predicted else None,
        "recall": tp / labeled if labeled else None,
        "owner_accuracy": counts["owner_correct"] / tp if tp else None,
        "date_accuracy": counts["date_correct"] / tp if tp else None,
        "targets": {"precision": 0.90, "recall": 0.80},
        "checks": {"precision_target": bool(predicted and 10 * tp >= 9 * predicted),
                   "recall_target": bool(labeled and 5 * tp >= 4 * labeled),
                   "verified_assignments": counts["auto_assigned"] == counts["auto_verified"]},
    }


def timing_report(pairs, executions):
    if len(pairs) != 3 or not pairs.keys() <= executions.keys():
        raise ValueError("Provide exactly three timing pairs for scored meetings")
    totals = {mode: dict.fromkeys(TIMES, 0) for mode in MODES}
    for code, pair in pairs.items():
        if pair["order"] not in (list(MODES), list(reversed(MODES))):
            raise ValueError(f"{code}: record the order of manual and automated runs")
        if pair["manual"].get("tuned_prompt") is not False:
            raise ValueError(f"{code}: manual operator must not have tuned the prompt")
        if pair["automated"].get("execution_id") != executions[code]:
            raise ValueError(f"{code}: automated timing must reference the scored execution")
        for mode in MODES:
            run = pair[mode]
            if not nonempty(run.get("operator")) or not nonempty(run.get("familiarity")):
                raise ValueError(f"{code}: record {mode} operator and prior familiarity")
            for metric in TIMES:
                value = run[metric]
                if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                    raise ValueError(f"{code}: {mode} {metric} must be a finite, nonnegative number")
                totals[mode][metric] += value
            if run["active_chair_seconds"] > run["elapsed_seconds"]:
                raise ValueError(f"{code}: {mode} active chair time exceeds elapsed time")
    return {"pairs": pairs, "totals": totals}


def evaluate(split, data, skip_timing=False):
    manifest = freeze(split)
    if data["freeze"] != manifest:
        raise ValueError("Input freeze does not match the workflow, prompt and fixtures in this checkout")
    label_dir = ROOT / "fixtures" / "eval_labels" / SPLITS[split]
    paths = sorted(label_dir.glob("*.json"))
    fixture_dir = ROOT / "fixtures" / "eval" / SPLITS[split]
    fixture_codes = {path.parent.name for path in fixture_dir.glob("*/meeting.json")}
    runs = data["meetings"]
    if len(fixture_codes) != 6 or set(runs) != fixture_codes or {path.stem for path in paths} != fixture_codes:
        raise ValueError("Run data must contain exactly the meetings in the selected split")
    results = {}
    executions = {}
    for path in paths:
        code = path.stem
        meeting = transcript(fixture_dir / code)
        labels = read_json(path)
        run = runs[code]
        if (run["meeting_id"] != meeting["meeting_id"] or labels["meeting_id"] != meeting["meeting_id"]
                or run["part_id"] != meeting["part_id"] or not nonempty(run["execution_id"])):
            raise ValueError(f"{code}: resolution snapshot must identify the fixture and workflow execution")
        executions[code] = run["execution_id"]
        results[code] = score_meeting(meeting, labels["commitments"], run["actions"],
                                      run["matches"], run["verified_users"])
    if len(set(executions.values())) != len(executions):
        raise ValueError("Each meeting must identify a separate workflow execution")
    timing = None
    if not skip_timing:
        if split == "held-out" and "timing_pairs" not in data:
            raise ValueError("Held-out evaluation requires three timing pairs")
        if "timing_pairs" in data:
            timing = timing_report(data["timing_pairs"], executions)
    return {"freeze": manifest, "aggregate": summarize(results.values()), "meetings": results, "timing": timing}


def main(argv=None):
    description, _, instructions = __doc__.partition("\n\n")
    parser = argparse.ArgumentParser(description=description, epilog=instructions.strip(),
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--split", choices=SPLITS, required=True)
    parser.add_argument("--skip-timing", action="store_true", help="score actions without comparing elapsed and chair time")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--freeze", action="store_true", help="print manifest to save before running n8n")
    mode.add_argument("--transcript", metavar="CODE", help="print the v1 transcript input without labels")
    mode.add_argument("--input", type=Path, help="read a saved evaluation bundle (default: output/evaluation/<split>.json)")
    args = parser.parse_args(argv)
    if args.freeze:
        result = freeze(args.split)
    elif args.transcript:
        directory = ROOT / "fixtures" / "eval" / SPLITS[args.split]
        meetings = {path.name: path for path in directory.iterdir() if (path / "meeting.json").is_file()}
        if args.transcript not in meetings:
            parser.error("unknown transcript code")
        result = transcript(meetings[args.transcript])
    else:
        source = args.input or ROOT / "output" / "evaluation" / f"{args.split}.json"
        result = evaluate(args.split, read_json(source), skip_timing=args.skip_timing)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"Evaluation input error: {exc}") from None
