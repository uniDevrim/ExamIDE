"""Instructor review signals and consent-scoped ProgSnap2 export."""

import csv
import hashlib
import hmac
import io
import os
from datetime import datetime
from zipfile import ZIP_DEFLATED, ZipFile

from . import timemachine as tm


def review_flags(records):
    block_size = int(os.getenv("EXAMIDE_REVIEW_BLOCK_SIZE", "100"))
    rate = int(os.getenv("EXAMIDE_REVIEW_CHARS_PER_MINUTE", "400"))
    previous = {}
    flags = []
    lost_focus = None
    returned = None
    for record in records:
        when = datetime.fromisoformat(record["timestamp"])
        kind = record.get("kind")
        question = record.get("question_id")
        code = record.get("code")
        if kind == "focus_lost" and lost_focus is None:
            lost_focus = when
        elif kind == "focus_returned" and lost_focus:
            flags.append({"kind": "focus_gap", "timestamp": record["timestamp"],
                          "question_id": question, "seconds": max(0, round((when - lost_focus).total_seconds()))})
            lost_focus = None
            returned = when
        elif kind in {"paste", "cut", "copy", "reference", "concurrent_login", "ip_change"}:
            flags.append({"kind": kind, "timestamp": record["timestamp"], "question_id": question})
        if code is None:
            continue
        prior = previous.get(question)
        previous[question] = (code, when)
        if prior:
            old_code, old_time = prior
            growth = len(code) - len(old_code)
            seconds = (when - old_time).total_seconds()
            reasons = []
            if growth >= block_size:
                reasons.append("block_insertion")
            if growth >= 20 and seconds >= 2 and growth * 60 / seconds >= rate:
                reasons.append("writing_rate")
            if growth >= block_size and returned and 0 <= (when - returned).total_seconds() <= 15:
                reasons.append("post_focus_insertion")
            flags.extend({"kind": reason, "timestamp": record["timestamp"],
                          "question_id": question, "characters": growth} for reason in reasons)
    return flags


def pseudonym(secret, exam_id, student):
    message = f"{exam_id}\0{student}".encode()
    return "OGR_" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def csv_bytes(rows):
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows(rows)
    return stream.getvalue().encode("utf-8")


def progsnap_export(exam_id, secret):
    output = io.BytesIO()
    metadata = [
        ("Property", "Value"), ("Version", "8"), ("IsEventOrderingConsistent", "true"),
        ("EventOrderScope", "Restricted"), ("EventOrderScopeColumns", "SubjectID"),
        ("CodeStateRepresentation", "Directory"),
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
        for student in tm.participants(exam_id, consenting_only=True):
            subject = pseudonym(secret, exam_id, student)
            current_files = {}
            state_id = "empty"
            for sequence, record in enumerate(tm.process_history(exam_id, student), start=1):
                event_id = str(len(rows))
                code = record.get("code")
                kind = record.get("kind", "autosave")
                event_type = snapshot_events.get(kind, "File.Edit")
                question_id = record.get("question_id")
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
