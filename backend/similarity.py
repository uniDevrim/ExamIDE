"""Review-only final-code similarity based on token fingerprints."""

import hashlib
import heapq
import io
import keyword
import re
import tokenize
from collections import deque
from difflib import SequenceMatcher
from itertools import combinations, islice, zip_longest

from .driver_generator import generate_starter_code
from .sandbox import LANGUAGES

GRAM_SIZE = 7
WINDOW_SIZE = 4
MIN_FINGERPRINTS = 5
MIN_SIMILARITY = 0.35
PAIR_LIMIT = 20
DIFF_PAGE_SIZE = 200

SYNTAX_WORDS = set("""
    abstract as base bool break byte case catch char class const constexpr continue default delegate do
    double else enum event explicit extern false finally fixed float for foreach friend goto if
    implicit in inline int interface internal is lock long namespace new noexcept null nullptr operator
    out override params private protected public readonly ref return sealed short signed sizeof stackalloc
    static struct switch template this throw true try typedef typename union unsigned using var virtual
    void volatile wchar_t where while yield
""".split())
SCANNER = re.compile(
    r"""(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)|(?P<string>@"(?:[^"]|"")*"|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
    r"""|(?P<number>\b\d[\w.]*\b)|(?P<word>\b[^\W\d]\w*\b)|(?P<symbol>[^\s])"""
)


def normalize(source, language, starter=""):
    starter_lines = {line.strip() for line in starter.splitlines() if line.strip()}
    source = "\n".join(line for line in source.splitlines() if line.strip() not in starter_lines)
    if language == "python":
        words = []
        try:
            for token in tokenize.generate_tokens(io.StringIO(source).readline):
                if token.type == tokenize.NAME:
                    words.append(token.string if keyword.iskeyword(token.string) else "@identifier")
                elif token.type in {tokenize.NUMBER, tokenize.STRING}:
                    words.append("@number" if token.type == tokenize.NUMBER else "@string")
                elif token.type in {tokenize.INDENT, tokenize.DEDENT}:
                    words.append("@indent" if token.type == tokenize.INDENT else "@dedent")
                elif token.type == tokenize.OP:
                    words.append(token.string)
            return words
        except (IndentationError, tokenize.TokenError):
            # Keep tokens from an incomplete answer up to the tokenizer error.
            return words

    return [
        match.group() if match.lastgroup == "symbol" or match.group() in SYNTAX_WORDS else
        {"word": "@identifier", "number": "@number", "string": "@string"}[match.lastgroup]
        for match in SCANNER.finditer(source) if match.lastgroup != "comment"
    ]


def fingerprints(tokens):
    count = len(tokens) - GRAM_SIZE + 1
    if count < WINDOW_SIZE:
        return set()
    window = deque()
    selected = set()
    for index in range(count):
        gram = "\0".join(tokens[index:index + GRAM_SIZE]).encode()
        digest = hashlib.blake2b(gram, digest_size=8).digest()
        while window and window[-1][1] >= digest:
            window.pop()
        window.append((index, digest))
        if window[0][0] <= index - WINDOW_SIZE:
            window.popleft()
        if index >= WINDOW_SIZE - 1:
            selected.add(window[0][1])
    return selected


def submitted_answers(report):
    questions = {}
    for row in report:
        work = row["work"]
        language = work.get("language")
        if language not in LANGUAGES:
            continue
        definitions = work.get("questions", {})
        for question_id, code in work.get("answers", {}).items():
            if not isinstance(code, str) or not code.strip():
                continue
            definition = definitions.get(question_id[1:], {})
            starter = definition.get("starter-code", definition.get("starter_code"))
            if isinstance(starter, dict):
                starter = starter.get(language)
            if starter is None and definition.get("function_name"):
                try:
                    starter = generate_starter_code(language, definition["function_name"],
                                                    definition.get("parameters", []), definition.get("return_type", ""))
                except (KeyError, TypeError, ValueError):
                    starter = None
            questions.setdefault(question_id, {})[row["student_no"]] = (language, code, starter or "")
    return questions


def matching_pairs(answers):
    candidates = []
    for student, (language, code, starter) in answers.items():
        signature = fingerprints(normalize(code, language, starter))
        if len(signature) >= MIN_FINGERPRINTS:
            candidates.append((student, language, signature))

    def pairs():
        for (left, first_lang, first), (right, second_lang, second) in combinations(candidates, 2):
            if first_lang != second_lang or min(len(first), len(second)) < MIN_SIMILARITY * max(len(first), len(second)):
                continue
            shared = len(first & second)
            score = shared / (len(first) + len(second) - shared)
            if score >= MIN_SIMILARITY:
                yield {"left": left, "right": right, "score": round(score, 4), "shared_fingerprints": shared}

    return heapq.nlargest(PAIR_LIMIT, pairs(), key=lambda pair: (pair["score"], pair["shared_fingerprints"]))


def compare_lines(first, second, offset=0):
    left, right = first.splitlines(), second.splitlines()

    def rows():
        for tag, a, b, c, d in SequenceMatcher(None, left, right).get_opcodes():
            for x, y in zip_longest(range(a, b), range(c, d)):
                yield {
                    "left": (x + 1, left[x]) if x is not None else None,
                    "right": (y + 1, right[y]) if y is not None else None,
                    "changed": tag != "equal",
                }

    page = list(islice(rows(), offset, offset + DIFF_PAGE_SIZE + 1))
    return {"rows": page[:DIFF_PAGE_SIZE], "offset": offset,
            "next_offset": offset + DIFF_PAGE_SIZE if len(page) > DIFF_PAGE_SIZE else None}
