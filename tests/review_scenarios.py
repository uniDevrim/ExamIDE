"""Evaluate review rules on 40 deterministic synthetic editing sessions."""

import json
import random
from datetime import datetime, timedelta, timezone

from backend.process_review import REVIEW_SIGNALS, default_thresholds, review_flags


def timeline(rng, scenario):
    starting = datetime(2026, 1, 1, tzinfo=timezone.utc)
    records = []
    edits = []
    elapsed = 0
    offset = 0

    def timestamp():
        return (starting + timedelta(seconds=elapsed)).isoformat()

    def event(kind):
        records.append({"kind": kind, "question_id": "q1", "timestamp": timestamp()})

    def edit(characters, source, replaced=0):
        nonlocal offset
        edits.append({
            "kind": "edit", "timestamp": timestamp(), "question_id": "q1", "source": source,
            "range_offset": max(0, offset - replaced), "range_length": replaced,
            "inserted_length": characters, "characters": characters,
        })
        offset += characters - replaced

    for interval in range(16):
        rapid = scenario == "retyping" and 5 <= interval <= 13
        elapsed += rng.uniform(0.7, 1.8) if rapid else rng.uniform(3, 7)
        if interval == 7 and scenario == "focus_then_paste":
            event("focus_lost")
            elapsed += rng.randint(2, 8)
            event("focus_returned")
        if interval == 7 and scenario in {"paste", "focus_then_paste"}:
            if scenario == "paste" and rng.random() < 0.30:
                event("paste")
            growth = rng.randint(70, 210)
            edit(growth, "input", replaced=min(growth, offset))
        elif interval == 8 and scenario == "normal" and rng.random() < 0.30:
            edit(rng.randint(80, 140), "suggestion")
        else:
            edit(rng.randint(9, 17) if rapid else rng.randint(2, 9), "type")
    return records, edits


def evaluate(scenarios, thresholds, rule=None):
    true_positive = false_positive = false_negative = 0
    for scenario, records, edits in scenarios:
        expected = scenario != "normal"
        signals = {row["kind"] for row in review_flags(records, edits, thresholds)}
        flagged = rule in signals if rule else bool(signals & REVIEW_SIGNALS)
        true_positive += expected and flagged
        false_positive += not expected and flagged
        false_negative += expected and not flagged
    precision = true_positive / max(1, true_positive + false_positive)
    recall = true_positive / max(1, true_positive + false_negative)
    return {"precision": precision, "recall": recall,
            "f1": 2 * precision * recall / (precision + recall) if precision + recall else 0,
            "true_positive": true_positive, "false_positive": false_positive,
            "false_negative": false_negative, "sessions": len(scenarios)}


if __name__ == "__main__":
    rng = random.Random(2026)
    scenarios = ["normal"] * 10 + ["paste"] * 4 + ["focus_then_paste"] * 3 + ["retyping"] * 3
    calibration, validation = [[(scenario, *timeline(rng, scenario)) for scenario in scenarios] for _ in range(2)]
    defaults = default_thresholds()
    candidates = [defaults, *({"block_size": block, "chars_per_minute": rate}
                              for block in (80, 100, 120) for rate in (320, 400, 480))]
    selected = max(candidates, key=lambda thresholds: evaluate(calibration, thresholds)["f1"])

    def report(sessions):
        return {"combined": evaluate(sessions, selected),
                "by_rule": {rule: evaluate(sessions, selected, rule) for rule in sorted(REVIEW_SIGNALS)}}

    print(json.dumps({"thresholds": selected, "calibration": report(calibration),
                      "validation": report(validation)}, indent=2))
