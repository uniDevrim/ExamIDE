"""Instructor review signals and consent-scoped ProgSnap2 export."""

import csv
import hashlib
import hmac
import io
import ipaddress
import os
import re
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from difflib import SequenceMatcher
from zipfile import ZIP_DEFLATED, ZipFile

from . import timemachine as tm


REVIEW_SIGNALS = {"block_insertion", "writing_rate", "post_focus_insertion", "paste"}
PROCESS_SIGNALS = {"paste", "cut", "copy", "drop", "contextmenu", "reference", "concurrent_login",
                   "ip_change", "fullscreen_enter", "fullscreen_exit", "window_small", "idle"}


def default_thresholds():
    return {"block_size": int(os.getenv("EXAMIDE_REVIEW_BLOCK_SIZE", "100")),
            "chars_per_minute": int(os.getenv("EXAMIDE_REVIEW_CHARS_PER_MINUTE", "400"))}


def exam_thresholds(exam_id):
    return tm.review_settings(exam_id) or default_thresholds()


def snapshot_insertions(previous, current):
    old = "".join(previous.split())
    new = "".join(current.split())
    if new.startswith(old):
        return len(new) - len(old)
    if max(len(old), len(new)) > 4096:
        return max(0, len(new) - len(old))
    return sum(end - start for tag, _, _, start, end in SequenceMatcher(None, old, new).get_opcodes()
               if tag in {"insert", "replace"})


def event_time(record):
    when = datetime.fromisoformat(record["timestamp"])
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def review_flags(records, edits=(), thresholds=None):
    thresholds = thresholds or default_thresholds()
    block_size = thresholds["block_size"]
    rate = thresholds["chars_per_minute"]
    previous = {}
    last_edit = {}
    typing = defaultdict(deque)
    typing_counts = Counter()
    last_rate_flag = {}
    flags = []
    lost_focus = None
    returned = None
    timeline = [(event_time(record), record) for record in [*records, *edits]]
    for when, record in sorted(timeline, key=lambda event: (event[0], event[1].get("code") is not None)):
        kind = record.get("kind")
        question = record.get("question_id")
        code = record.get("code")
        info = {"timestamp": when.isoformat(), "question_id": question}
        if kind == "focus_lost" and lost_focus is None:
            lost_focus = when
            returned = None
        elif kind == "focus_returned" and lost_focus:
            flags.append(dict(info, kind="focus_gap", seconds=max(0, round((when - lost_focus).total_seconds()))))
            lost_focus = None
            returned = when
        elif kind in PROCESS_SIGNALS:
            flags.append(dict(info, kind=kind))

        if kind == "edit":
            last_edit[question] = when
        if kind == "edit" and record["source"] in {"input", "type"}:
            characters = record["characters"]
            evidence = "edit"
            large = record["source"] != "type" and characters >= block_size
            recent = typing[question]
            while recent and (when - recent[0][0]).total_seconds() > 20:
                typing_counts[question] -= recent.popleft()[1]
            if characters and not large:
                recent.append((when, characters))
                typing_counts[question] += characters
            seconds = (when - recent[0][0]).total_seconds() if recent else 0
            alert_after = last_rate_flag.get(question)
            fast = (characters > 0 and not large and seconds >= 5 and typing_counts[question] >= 20
                    and typing_counts[question] * 60 >= rate * seconds
                    and (alert_after is None or (when - alert_after).total_seconds() >= 60))
            if fast:
                last_rate_flag[question] = when
        elif code is not None:
            prior = previous.get(question)
            previous[question] = (code, when)
            if prior is None:
                continue
            old, old_time = prior
            if question in last_edit and last_edit[question] >= old_time:
                continue
            characters = snapshot_insertions(old, code)
            evidence = "snapshot"
            seconds = (when - old_time).total_seconds()
            large = characters >= block_size
            fast = characters >= 20 and seconds >= 2 and characters * 60 >= rate * seconds
        else:
            continue
        if large:
            flags.append(dict(info, kind="block_insertion", characters=characters, evidence=evidence))
            if returned and 0 <= (when - returned).total_seconds() <= 15:
                flags.append(dict(info, kind="post_focus_insertion", characters=characters, evidence=evidence))
        if fast:
            observed = typing_counts[question] if evidence == "edit" else characters
            flags.append(dict(info, kind="writing_rate", characters=observed, evidence=evidence))
    return flags


def review_summary(exam_id, thresholds):
    rows = []
    for student in tm.review_roster(exam_id):
        student_no = student["student_no"]
        flags = review_flags(tm.process_history(exam_id, student_no), tm.edit_history(exam_id, student_no), thresholds)
        counts = Counter(flag["kind"] for flag in flags)
        rows.append({
            **student, "flags_count": len(flags), "counts": dict(counts),
            "focus_away_seconds": sum(flag.get("seconds", 0) for flag in flags),
            "priority": sum(counts[kind] for kind in REVIEW_SIGNALS),
            "latest_flag": flags[-1] if flags else None,
        })
    return sorted(rows, key=lambda row: (-row["priority"], row["student_no"]))

def pseudonym(secret, exam_id, student):
    message = f"{exam_id}\0{student}".encode()
    return "OGR_" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def csv_bytes(rows):
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows(rows)
    return stream.getvalue().encode("utf-8")


def identifier_redactor(roster):
    values = {row[key] for row in roster for key in ("student_no", "first_name", "last_name", "ip")
              if row[key]}
    identities = re.compile(r"(?<!\w)(?:" + "|".join(
        re.escape(value) for value in sorted(values, key=lambda value: (-len(value), value))
    ) + r")(?!\w)", re.IGNORECASE) if values else None
    addresses = re.compile(r"(?<![\w.:])(?:[0-9]{1,3}(?:\.[0-9]{1,3}){3}|[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]+)(?![\w:])")

    def redact_address(match):
        word = match[0]
        try:
            ipaddress.ip_address(word.rstrip("."))
        except ValueError:
            return word
        return "[redacted]" + ("." if word.endswith(".") else "")

    def redact(text):
        if text is None:
            return None
        text = addresses.sub(redact_address, text)
        return identities.sub("[redacted]", text) if identities else text

    return redact


def progsnap_export(exam_id, secret, *, sequential=False):
    output = io.BytesIO()
    redact = identifier_redactor(tm.roster_identifiers(exam_id))
    consenting = tm.participants(exam_id, consenting_only=True)
    subjects = sorted((pseudonym(secret, exam_id, student), student) for student in consenting)
    metadata = [
        ("Property", "Value"), ("Version", "8"), ("IsEventOrderingConsistent", "true"),
        ("EventOrderScope", "Restricted"), ("EventOrderScopeColumns", "SubjectID"),
        ("CodeStateRepresentation", "Directory"),
        ("X-IdentityRedaction", "Known roster identifiers and address literals are redacted in source files."),
        ("X-EventTypes", "X-RunRequest and X-TestRequest are pre-execution snapshots. "
         "X-SubmissionSnapshot is a submission snapshot. X-focus_lost and X-focus_returned "
         "are browser focus transitions. X-copy, X-cut and X-paste are clipboard attempts."),
    ]
    rows = [("EventID", "SubjectID", "EventType", "ToolInstances", "CodeStateID",
             "ServerTimestamp", "Order", "ProblemID", "ResourceID", "CodeStateSection",
             "EditType", "EventInitiator")]
    snapshot_events = {"submit": "X-SubmissionSnapshot", "run": "X-RunRequest", "test": "X-TestRequest"}
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        state_ids = {"empty"}
        archive.writestr("CodeStates/empty/", "")
        for index, (hashed, student) in enumerate(subjects, 1):
            subject = f"OGR_{index:02d}" if sequential else hashed
            current_files = {}
            state_id = "empty"
            for sequence, record in enumerate(tm.process_history(exam_id, student), start=1):
                event_id = str(len(rows))
                code = redact(record.get("code"))
                kind = record.get("kind", "autosave")
                event_type = snapshot_events.get(kind, "File.Edit")
                question_id = record.get("question_id")
                if question_id and (redact(question_id) != question_id
                                    or redact(question_id.removeprefix("q")) != question_id.removeprefix("q")):
                    question_id = "ID_" + hmac.new(secret.encode(), question_id.encode(), hashlib.sha256).hexdigest()
                resource_id = None
                section = None
                if code is None:
                    if kind == "reference":
                        event_type = "Resource.View"
                        resource_id, question_id = question_id, None
                    else:
                        event_type = "X-" + kind
                else:
                    extension = {"python": "py", "cpp": "cpp", "csharp": "cs"}.get(record.get("language"), "txt")
                    section = f"{question_id}.{extension}"
                    current_files[section] = code
                    digest = hashlib.sha256(csv_bytes(sorted(current_files.items()))).hexdigest()
                    state_id = digest
                    if state_id not in state_ids:
                        for filename, contents in current_files.items():
                            archive.writestr(f"CodeStates/{state_id}/{filename}", contents)
                        state_ids.add(state_id)
                rows.append((event_id, subject, event_type, "ExamIDE", state_id,
                             record["timestamp"], sequence, question_id, resource_id, section,
                             "GenericEdit" if event_type == "File.Edit" else None,
                             "ToolTimedEvent" if event_type == "File.Edit" else None))
        archive.writestr("DatasetMetadata.csv", csv_bytes(metadata))
        archive.writestr("MainTable.csv", csv_bytes(rows))
    output.seek(0)
    return output
