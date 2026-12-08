"""Deterministic integer variants for instructor-authored questions."""

import hashlib
import json
import keyword
import math
import random
import re
from string import Template

from .sandbox import DEFAULT_RUN_MEMORY, LANGUAGES

ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
TYPE = re.compile(r"[A-Za-z_][A-Za-z_0-9.:<>\[\], *&?]*")


class InvalidQuestion(ValueError):
    pass


def valid_type(value, *, optional=False, language=None):
    if not isinstance(value, str) or len(value) > 128:
        return False
    value = value.strip()
    if not value:
        return optional
    if not TYPE.fullmatch(value):
        return False
    if language == "cpp" and ("?" in value or "." in value):
        return False
    brackets = []
    previous = ""
    for character in value:
        if character in "<[":
            brackets.append(character)
        elif character == ",":
            if not brackets or (language == "cpp" and brackets[-1] != "<"):
                return False
            if brackets[-1] == "<" and previous in ("<", ","):
                return False
        elif character in ">]":
            if not brackets or brackets.pop() != {">": "<", "]": "["}[character]:
                return False
            if character == ">" and previous in ("<", ","):
                return False
            if character == "]" and language == "cpp" and previous != "[":
                return False
        if not character.isspace():
            previous = character
    return not brackets


def validate_question_metadata(key, question, language):
    def invalid(field):
        return InvalidQuestion(f"Question {key}: invalid {field}")

    if not valid_id(key) or not isinstance(question, dict):
        raise invalid("question definition")
    for field in ("title", "description"):
        if field in question and not isinstance(question[field], str):
            raise invalid(field)
    name = question.get("function_name", "")
    if not isinstance(name, str) or (name and (
        not NAME.fullmatch(name) or (language == "python" and keyword.iskeyword(name))
    )):
        raise invalid("function_name")
    parameters = question.get("parameters", [])
    if not isinstance(parameters, list):
        raise invalid("parameters")
    names = set()
    for parameter in parameters:
        if not isinstance(parameter, dict):
            raise invalid("parameters")
        param_name = parameter.get("name")
        if (not isinstance(param_name, str) or not NAME.fullmatch(param_name) or param_name in names
                or (language == "python" and keyword.iskeyword(param_name))):
            raise invalid("parameters.name")
        names.add(param_name)
        if not valid_type(parameter.get("type"), language=language) or parameter["type"].strip() == "void":
            raise invalid("parameters.type")
    if not valid_type(question.get("return_type", ""), optional=True, language=language):
        raise invalid("return_type")
    for field in ("starter_code", "starter-code"):
        if field in question:
            starter = question[field]
            if not isinstance(starter, str) and not (
                isinstance(starter, dict) and all(lang in LANGUAGES and isinstance(code, str)
                                                      for lang, code in starter.items())
            ):
                raise invalid(field)
    timeout = question.get("run-time-limit", 10)
    try:
        valid_timeout = type(timeout) in (str, int, float) and 1 <= int(timeout) <= 10
    except (ValueError, OverflowError):
        valid_timeout = False
    if not valid_timeout:
        raise invalid("run-time-limit")
    memory = question.get("memory-limit", DEFAULT_RUN_MEMORY)
    if type(memory) is not int or not 64 <= memory <= 512:
        raise invalid("memory-limit")
    if "difficulty" in question and question["difficulty"] not in ("easy", "medium", "hard"):
        raise invalid("difficulty")
    points = question.get("points", 0)
    if type(points) not in (int, float) or not 0 <= points <= 10000:
        raise invalid("points")


def validate_question(key, question, language):
    validate_question_metadata(key, question, language)
    tests = question.get("test-cases", [])
    if not isinstance(tests, list) or len(tests) > 50 or any(
        not isinstance(test, dict) or "input" not in test or not ({"expected", "output"} & test.keys())
        or ("visible" in test and type(test["visible"]) is not bool)
        for test in tests
    ):
        raise InvalidQuestion(f"Question {key}: invalid test-cases")
    try:
        json.dumps(tests, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise InvalidQuestion(f"Question {key}: invalid test-cases") from exc


def public_cases(tests):
    if any("visible" in test for test in tests):
        return [test for test in tests if test.get("visible") is True]
    return tests[:2]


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


def _variant_bounds(definitions, base, rng=None):
    if not isinstance(definitions, dict) or len(definitions) > 32:
        raise ValueError("Invalid variant variables")
    values = dict(base)
    for name, definition in definitions.items():
        if not NAME.fullmatch(name):
            raise ValueError("Invalid variant variable name")
        if isinstance(definition, list) and len(definition) == 2:
            lower, upper = definition
            if type(lower) is type(upper) is int and -1_000_000 <= lower <= upper <= 1_000_000:
                if rng is not None:
                    lower = upper = rng.randint(lower, upper)
                values[name] = (lower, upper)
                continue
        if isinstance(definition, dict) and len(definition) == 1:
            operator, operands = next(iter(definition.items()))
            if operator in {"add", "subtract", "multiply"} and isinstance(operands, list) and len(operands) == 2:
                left, right = (values.get(item) if isinstance(item, str) else
                               (item, item) if type(item) is int else None for item in operands)
                if left is not None and right is not None:
                    if operator == "add":
                        bounds = (left[0] + right[0], left[1] + right[1])
                    elif operator == "subtract":
                        bounds = (left[0] - right[1], left[1] - right[0])
                    else:
                        products = [a * b for a in left for b in right]
                        bounds = (min(products), max(products))
                    if max(map(abs, bounds)) <= 1_000_000_000:
                        values[name] = bounds
                        continue
        raise ValueError(f"Invalid definition or out-of-range values for {name}")
    return values


def values_for(definitions, rng, base=None):
    point_bounds = {key: (value, value) for key, value in (base or {}).items()}
    return {key: lower for key, (lower, _) in _variant_bounds(definitions, point_bounds, rng).items()}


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
    for field, maximum in (("integrity_disclosure", 20_000), ("research_disclosure", 20_000),
                           ("consent_version", 80)):
        if field in exam and (not isinstance(exam[field], str) or not 1 <= len(exam[field]) <= maximum):
            raise ValueError(f"Invalid {field}")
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
        validate_question(key, question, language)
        try:
            bounds = _variant_bounds(question.get("variables", {}), {})
            for case in question.get("test-cases", []):
                _variant_bounds(case.get("variables", {}), bounds)
        except ValueError as exc:
            raise InvalidQuestion(f"Question {key}: {exc}") from exc
    for key, question in questions_for(exam, "validation", "validation").items():
        validate_question(key, question, language)
