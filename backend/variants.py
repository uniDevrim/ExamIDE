"""Deterministic integer variants for instructor-authored questions."""

import hashlib
import json
import math
import random
import re
from string import Template

from .sandbox import LANGUAGES

ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def question_key(identifier, questions):
    if not isinstance(identifier, str):
        return None
    if identifier.startswith("q") and identifier[1:] in questions:
        return identifier[1:]
    return identifier if identifier in questions else None


def duration_seconds(value):
    parts = str(value).split(":")
    if len(parts) not in (1, 2, 3):
        raise ValueError("Invalid exam duration")
    units = {1: (60,), 2: (60, 1), 3: (3600, 60, 1)}[len(parts)]
    seconds = sum(float(part) * unit for part, unit in zip(parts, units))
    if not math.isfinite(seconds) or not 0 < seconds <= 86400:
        raise ValueError("Exam duration must be between 0 and 24 hours")
    return seconds


def values_for(definitions, rng, base=None):
    if not isinstance(definitions, dict) or len(definitions) > 32:
        raise ValueError("Invalid variant variables")
    values = dict(base or {})
    for name, definition in definitions.items():
        if not NAME.fullmatch(name):
            raise ValueError("Invalid variant variable name")
        if isinstance(definition, list) and len(definition) == 2:
            lower, upper = definition
            if type(lower) is type(upper) is int and -1_000_000 <= lower <= upper <= 1_000_000:
                values[name] = rng.randint(lower, upper)
                continue
        if isinstance(definition, dict) and len(definition) == 1:
            operator, operands = next(iter(definition.items()))
            if operator in {"add", "subtract", "multiply"} and isinstance(operands, list) and len(operands) == 2:
                left, right = (values.get(item, item) if isinstance(item, str) else item for item in operands)
                if type(left) is type(right) is int:
                    computed = {"add": left + right, "subtract": left - right, "multiply": left * right}[operator]
                    if abs(computed) <= 1_000_000_000:
                        values[name] = computed
                        continue
        raise ValueError(f"Invalid definition for {name}")
    return values


def render(value, variables):
    if isinstance(value, str):
        if value.startswith("${") and value.endswith("}") and value[2:-1] in variables:
            return variables[value[2:-1]]
        return Template(value).substitute(variables)
    if isinstance(value, list):
        return [render(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: render(item, variables) for key, item in value.items()}
    return value


def questions_for(exam, student, seed):
    random_seed = hashlib.sha256(json.dumps([seed, student]).encode()).digest()
    rng = random.Random(random_seed)
    questions = {}
    for key, question in exam.get("questions", {}).items():
        variant = question.get("variables", {})
        cases = question.get("test-cases", [])
        if not variant and not any("variables" in case for case in cases):
            questions[key] = question
            continue
        variables = values_for(variant, rng)
        rendered = dict(question)
        for field in ("title", "description", "starter-code", "starter_code"):
            if field in question:
                value = render(question[field], variables)
                rendered[field] = str(value) if field in {"title", "description"} else value
        rendered["test-cases"] = [
            render({key: value for key, value in case.items() if key != "variables"},
                   values_for(case.get("variables", {}), rng, variables))
            for case in cases
        ]
        questions[key] = rendered
    return questions


def validate_exam(exam, language):
    if not isinstance(exam, dict) or language not in LANGUAGES:
        raise ValueError("Exam and supported language are required")
    if not valid_id(exam.get("exam_id", "exam_001")):
        raise ValueError("Invalid exam ID")
    if any(type(exam.get(flag, False)) is not bool for flag in ("shuffle_questions", "research_opt_in")):
        raise ValueError("Exam feature flags must be true or false")
    duration_seconds(exam.get("time", ""))
    resources = exam.get("resources", {})
    if not isinstance(resources, dict) or len(resources) > 10 or any(
        not valid_id(key) or not isinstance(item, dict)
        or not isinstance(item.get("title"), str) or not 1 <= len(item["title"]) <= 100
        or not isinstance(item.get("text"), str) or len(item["text"]) > 100_000
        for key, item in resources.items()
    ):
        raise ValueError("Invalid exam resources")
    questions = exam.get("questions")
    if not isinstance(questions, dict) or not 1 <= len(questions) <= 40:
        raise ValueError("Exam must have between 1 and 40 questions")
    for key, question in questions.items():
        if not valid_id(key) or not isinstance(question, dict):
            raise ValueError("Invalid question")
        name = question.get("function_name")
        if name and (not isinstance(name, str) or not NAME.fullmatch(name)):
            raise ValueError("Invalid function name")
        timeout = question.get("run-time-limit", 10)
        if type(timeout) not in (str, int, float) or not 1 <= int(timeout) <= 10:
            raise ValueError("Question runtime must be between 1 and 10 seconds")
        points = question.get("points", 0)
        if type(points) not in (int, float) or not math.isfinite(points) or not 0 <= points <= 10000:
            raise ValueError("Invalid question points")
        tests = question.get("test-cases", [])
        if not isinstance(tests, list) or len(tests) > 50 or any(
            not isinstance(test, dict) or "input" not in test or not ({"expected", "output"} & test.keys())
            for test in tests
        ):
            raise ValueError("Invalid test cases")
    questions_for(exam, "validation", "validation")
