"""Evaluate review rules on 40 deterministic synthetic editing sessions."""

import json
import random
from datetime import datetime, timedelta, timezone

from backend.process_review import review_flags

ALERTS = {"block_insertion", "writing_rate", "post_focus_insertion", "paste"}


def timeline(rng, simulated_help):
    starting = datetime(2026, 1, 1, tzinfo=timezone.utc)
    records = []
    text = ""
    elapsed = 0

    def event(kind, code=None):
        records.append({"kind": kind, "code": code, "question_id": "q1",
                        "timestamp": (starting + timedelta(seconds=elapsed)).isoformat()})

    event("autosave", text)
    outlier = rng.randrange(5)
    for interval in range(1, 9):
        elapsed += 10
        if interval == 4 and outlier == 0:
            event("focus_lost")
            elapsed += rng.randint(2, 8)
            event("focus_returned")
        if interval == 5 and simulated_help and outlier == 1:
            event("paste")
        growth = rng.randint(5, 24)
        if interval == 5:
            if simulated_help:
                growth = rng.randint(15, 45) if outlier == 2 else rng.randint(100, 220)
            elif outlier == 3:
                growth = rng.randint(65, 120)
        text += "x" * growth
        event("autosave", text)
    return records


def evaluate(scenarios):
    true_positive = false_positive = false_negative = 0
    for expected, records in scenarios:
        flagged = any(row["kind"] in ALERTS for row in review_flags(records))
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
    calibration = [(label, timeline(rng, label)) for label in (False, True) for _ in range(10)]
    validation = [(label, timeline(rng, label)) for label in (False, True) for _ in range(10)]
    print(json.dumps({"calibration": evaluate(calibration), "validation": evaluate(validation)}, indent=2))
