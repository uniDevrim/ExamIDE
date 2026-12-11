"""Resolve instructor reference outputs through the isolated execution service."""

import hashlib
import json

from . import timemachine as tm
from .sandbox import OUTPUT_LIMIT
from .variants import InvalidQuestion


def _encode(value):
    return json.dumps(value, allow_nan=False, ensure_ascii=True, separators=(",", ":"))


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def needs_reference(case):
    return "expected" not in case and "output" not in case


def _checked_output(row, error):
    payload = row["output"]
    if len(payload) > OUTPUT_LIMIT or _digest(payload) != row["output_digest"]:
        raise error
    try:
        value = json.loads(payload)
        if _encode(value) != payload:
            raise error
        return value
    except (ValueError, RecursionError) as exc:
        raise error from exc


def resolve_cases(sandbox, exam_id, key, language, question, cases):
    pending = {}
    resolved = list(cases)
    source = question.get("reference_solution")
    signature = [key, language, source, {field: question[field] for field in (
        "function_name", "parameters", "return_type", "memory-limit", "run-time-limit",
    ) if field in question}]
    cache_error = InvalidQuestion(f"Soru {key}: kayıtlı referans çıktısı doğrulanamadı.")
    for index, case in enumerate(cases):
        if not needs_reference(case):
            continue
        if not source:
            raise InvalidQuestion(f"Soru {key}: referans çözüm eksik.")
        digest = _digest(_encode([signature, case["input"]]))
        cached = tm.reference_output(exam_id, digest)
        if cached is None:
            pending.setdefault(digest, []).append(index)
        else:
            resolved[index] = {**case, "expected": _checked_output(cached, cache_error)}
    if pending:
        inputs = [{"input": cases[indices[0]]["input"]} for indices in pending.values()]
        outputs = sandbox.case_outputs(source, language, question, inputs, isolate=True)
        if len(outputs) != len(inputs):
            raise InvalidQuestion(f"Soru {key}: eksik referans çıktısı.")
        for (digest, indices), output in zip(pending.items(), outputs):
            if output.get("status") != "success" or "actual" not in output:
                diagnosis = output.get("error_type")
                if diagnosis not in {"compilation", "runtime", "timeout", "resource_limit", "output_limit", "output_parse"}:
                    diagnosis = "runtime"
                raise InvalidQuestion(f"Soru {key}: referans çözüm çalıştırılamadı ({diagnosis}).")
            try:
                payload = _encode(output["actual"])
            except (TypeError, ValueError, RecursionError) as exc:
                raise InvalidQuestion(f"Soru {key}: geçersiz referans çıktısı.") from exc
            if len(payload) > OUTPUT_LIMIT:
                raise InvalidQuestion(f"Soru {key}: referans çıktısı sınırı aşıldı.")
            cached = tm.save_reference_output(exam_id, digest, payload, _digest(payload))
            value = _checked_output(cached, cache_error)
            for index in indices:
                resolved[index] = {**cases[index], "expected": value}
    return resolved
