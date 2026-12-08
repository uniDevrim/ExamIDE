"""Private execution protocol. Expected outputs and scoring stay in the web app."""

import base64
import os

import requests

from .sandbox import LANGUAGES, OUTPUT_LIMIT, OutputLimitExceeded, Sandbox, SandboxUnavailable

MAX_INPUTS = 50
BODY_LIMIT = 8 * 1024 * 1024


class RemoteSandbox(Sandbox):
    def __init__(self, url, token):
        super().__init__()
        if len(token) < 32:
            raise ValueError("Set EXAMIDE_GRADER_TOKEN to a separate secret of at least 32 characters")
        self.url = url.rstrip("/") + "/execute"
        self.token = token

    def start(self):
        pass

    def close(self):
        pass

    def execute(self, language, source, inputs, *, function=False, timeout=10):
        payload = {
            "language": language, "source": source, "function": function,
            "timeout": min(10, max(1, int(timeout))),
            "inputs": [{"stdin": data.decode("utf-8"), "nonce": nonce} for data, nonce in inputs],
        }
        try:
            with requests.Session() as session:
                session.trust_env = False
                with session.post(self.url, headers={"Authorization": "Bearer " + self.token}, json=payload,
                                  timeout=(3, 50 + 17 * len(inputs)), allow_redirects=False) as response:
                    if response.status_code == 422:
                        raise OutputLimitExceeded()
                    response.raise_for_status()
                    rows = response.json()["runs"]
            if len(rows) != len(inputs):
                raise ValueError("Wrong execution result count")
            return [(status, base64.b64decode(out, validate=True), base64.b64decode(err, validate=True), phase)
                    for status, out, err, phase in rows]
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            raise SandboxUnavailable("Grading service unavailable") from exc


def configured_sandbox():
    url = os.getenv("EXAMIDE_GRADER_URL")
    return RemoteSandbox(url, os.getenv("EXAMIDE_GRADER_TOKEN", "")) if url else Sandbox()


def decode_request(data):
    if not isinstance(data, dict) or set(data) != {"language", "source", "function", "timeout", "inputs"}:
        raise ValueError("Invalid execution request")
    language, source, function, timeout, inputs = (data[key] for key in
        ("language", "source", "function", "timeout", "inputs"))
    if (language not in LANGUAGES or not isinstance(source, str) or len(source.encode()) > 128 * 1024
            or type(function) is not bool or type(timeout) is not int or not 1 <= timeout <= 10
            or not isinstance(inputs, list) or not 1 <= len(inputs) <= MAX_INPUTS):
        raise ValueError("Invalid execution fields")
    decoded = []
    for item in inputs:
        if not isinstance(item, dict) or set(item) != {"stdin", "nonce"} or not isinstance(item["stdin"], str):
            raise ValueError("Invalid execution input")
        nonce = item["nonce"]
        if function:
            if not isinstance(nonce, str) or len(nonce) != 32 or any(c not in "0123456789abcdef" for c in nonce):
                raise ValueError("Invalid result nonce")
        elif nonce is not None:
            raise ValueError("Unexpected result nonce")
        decoded.append((item["stdin"].encode(), nonce))
    return language, source, decoded, function, timeout


def encode_runs(runs):
    for status, out, err, phase in runs:
        if len(out) + len(err) > OUTPUT_LIMIT:
            yield 125, "", base64.b64encode(b"Output exceeded 1 MiB").decode(), "output_limit"
        else:
            yield status, base64.b64encode(out).decode(), base64.b64encode(err).decode(), phase
