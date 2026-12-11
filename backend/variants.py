"""Validate and realize deterministic question pools and input generators."""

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
    source = question.get("reference_solution")
    if "reference_solution" in question and (
        not isinstance(source, str) or not source.strip() or len(source.encode()) > 64 * 1024
    ):
        raise InvalidQuestion(f"Question {key}: invalid reference_solution")
    tests = question.get("test-cases", [])
    if not isinstance(tests, list) or len(tests) > 50 or any(
        not isinstance(test, dict) or "input" not in test
        or (not source and not ({"expected", "output"} & test.keys()))
        or ("visible" in test and type(test["visible"]) is not bool)
        for test in tests
    ):
        raise InvalidQuestion(f"Question {key}: invalid test-cases")
    if type(question.get("shuffle_tests", False)) is not bool:
        raise InvalidQuestion(f"Question {key}: invalid shuffle_tests")
    if question.get("scoring", "proportional") not in ("proportional", "all_or_nothing", "manual"):
        raise InvalidQuestion(f"Question {key}: invalid scoring")
    if any(type(case.get("weight", 1)) not in (float, int) or not 0 < case.get("weight", 1) <= 10000
           for case in tests):
        raise InvalidQuestion(f"Question {key}: invalid weight")
    if "hidden_case_count" in question:
        count = question["hidden_case_count"]
        if type(count) is not int or not 0 <= count <= len(tests) - len(public_cases(tests)):
            raise InvalidQuestion(f"Question {key}: invalid hidden_case_count")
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


def _generated_value(definition, rng):
    kind = definition.get("type")
    if kind == "integer" and set(definition) == {"type", "min", "max"}:
        lower, upper = definition["min"], definition["max"]
        if type(lower) is type(upper) is int and -1_000_000 <= lower <= upper <= 1_000_000:
            if rng is not None:
                lower = upper = rng.randint(lower, upper)
            return (lower, upper)
    if kind in ("list", "string"):
        length = definition.get("length")
        if type(length) is int and 0 <= length <= 64:
            if kind == "list" and set(definition) == {"type", "length", "min", "max"}:
                lower, upper = definition["min"], definition["max"]
                if type(lower) is type(upper) is int and -1_000_000 <= lower <= upper <= 1_000_000:
                    return [rng.randint(lower, upper) if rng else lower for _ in range(length)]
            if kind == "string" and set(definition) == {"type", "length", "alphabet"}:
                alphabet = definition["alphabet"]
                if isinstance(alphabet, str) and 1 <= len(alphabet) <= 128 and alphabet.isprintable():
                    return "".join(rng.choice(alphabet) if rng else alphabet[0] for _ in range(length))
    return None


def _variant_bounds(definitions, base, rng=None):
    if not isinstance(definitions, dict) or len(definitions) > 32:
        raise ValueError("Invalid variant variables")
    values = dict(base)
    for name, definition in definitions.items():
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError("Invalid variant variable name")
        if isinstance(definition, list) and len(definition) == 2:
            lower, upper = definition
            if type(lower) is type(upper) is int and -1_000_000 <= lower <= upper <= 1_000_000:
                if rng is not None:
                    lower = upper = rng.randint(lower, upper)
                values[name] = (lower, upper)
                continue
        if isinstance(definition, dict) and "type" in definition:
            value = _generated_value(definition, rng)
            if value is not None:
                values[name] = value
                continue
        if isinstance(definition, dict) and len(definition) == 1:
            operator, operands = next(iter(definition.items()))
            if operator in {"add", "subtract", "multiply"} and isinstance(operands, list) and len(operands) == 2:
                left, right = (values.get(item) if isinstance(item, str) else
                               (item, item) if type(item) is int else None for item in operands)
                if isinstance(left, tuple) and isinstance(right, tuple):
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
    point_bounds = {key: (value, value) if type(value) is int else value for key, value in (base or {}).items()}
    return {key: value[0] if isinstance(value, tuple) else value
            for key, value in _variant_bounds(definitions, point_bounds, rng).items()}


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


def _rng(*parts):
    return random.Random(hashlib.sha256(json.dumps(parts).encode()).digest())


def assigned_keys(exam, student, seed):
    pools = exam.get("question_pools", [])
    choices = {}
    for index, pool in enumerate(pools):
        chosen = _rng(seed, student, "pool", index).choice(pool)
        choices.update((key, chosen) for key in pool)
    return list(dict.fromkeys(choices.get(key, key) for key in exam.get("questions", {})))


def realize_question(question, rng):
    variant = question.get("variables", {})
    cases = question.get("test-cases", [])
    if variant or any("variables" in case for case in cases):
        variables = values_for(variant, rng)
        rendered = dict(question)
        for field in ("title", "description", "starter-code", "starter_code"):
            if field in question:
                value = render(question[field], variables)
                rendered[field] = str(value) if field in {"title", "description"} else value
        cases = [
            render({key: value for key, value in case.items() if key != "variables"},
                   values_for(case.get("variables", {}), rng, variables))
            for case in cases
        ]
        question = {**rendered, "test-cases": cases}
    return question


def questions_for(exam, student, seed):
    rng = _rng(seed, student)
    assigned = assigned_keys(exam, student, seed)
    questions = {}
    for key, template in exam.get("questions", {}).items():
        question = realize_question(template, rng)
        if key in assigned:
            cases = [{**case, "_case_index": index} for index, case in enumerate(question.get("test-cases", []))]
            if cases:
                question = {**question, "test-cases": cases}
            if question.get("shuffle_tests") or "hidden_case_count" in question:
                case_rng = _rng(seed, student, "cases", key)
                explicit = any("visible" in case for case in cases)
                marked = [{**case, "visible": case.get("visible", False) if explicit else index < 2}
                          for index, case in enumerate(cases)]
                hidden = [index for index, case in enumerate(marked) if not case["visible"]]
                if "hidden_case_count" in question:
                    selected = set(case_rng.sample(hidden, question["hidden_case_count"]))
                    marked = [case for index, case in enumerate(marked) if case["visible"] or index in selected]
                if question.get("shuffle_tests"):
                    case_rng.shuffle(marked)
                question = {**question, "test-cases": marked}
                question.pop("hidden_case_count", None)
            questions[key] = question
    return {key: questions[key] for key in assigned}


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
    pools = exam.get("question_pools", [])
    if not isinstance(pools, list) or any(
        not isinstance(pool, list) or len(pool) < 2 or
        any(not valid_id(key) or key not in questions for key in pool) for pool in pools
    ):
        raise ValueError("Invalid question_pools")
    members = [key for pool in pools for key in pool]
    if len(members) != len(set(members)):
        raise ValueError("Each question can appear only once in question_pools")
    if pools and any("q" + key in questions for key in questions if isinstance(key, str)):
        raise ValueError("Pool question IDs would produce ambiguous answer identifiers")
    for key, question in questions.items():
        validate_question(key, question, language)
        try:
            bounds = _variant_bounds(question.get("variables", {}), {})
            for case in question.get("test-cases", []):
                _variant_bounds(case.get("variables", {}), bounds)
            validate_question(key, realize_question(question, _rng("validation", key)), language)
        except (KeyError, ValueError) as exc:
            raise InvalidQuestion(f"Question {key}: {exc}") from exc
