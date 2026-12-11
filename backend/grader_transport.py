"""Private execution protocol. Expected outputs and scoring stay in the web app."""

import base64
import json
import os

import requests

from .sandbox import DEFAULT_RUN_MEMORY, LANGUAGES, OUTPUT_LIMIT, OutputLimitExceeded, Sandbox, SandboxUnavailable
from .telemetry import request_id

MAX_INPUTS = 50
BODY_LIMIT = 8 * 1024 * 1024


class RemoteSandbox(Sandbox):
    def __init__(self, url, token):
        super().__init__()
        if len(token) < 32:
            raise ValueError("Set EXAMIDE_GRADER_TOKEN to a separate secret of at least 32 characters")
        self.url = url.rstrip("/") + "/execute"
        self.metrics_url = url.rstrip("/") + "/metrics"
        self.token = token

    def start(self):
        pass

    def close(self):
        pass

    def metrics(self):
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.get(self.metrics_url, headers={"Authorization": "Bearer " + self.token},
                                       timeout=(2, 3), allow_redirects=False)
                response.raise_for_status()
                return response.json()
        except (requests.RequestException, ValueError) as exc:
            raise SandboxUnavailable("Grader metrics unavailable") from exc

    def execute(self, language, source, inputs, *, function=False, timeout=10,
                memory_mib=DEFAULT_RUN_MEMORY, isolate_on_crash=False):
        payload = {
            "language": language, "source": source, "function": function,
            "timeout": min(10, max(1, int(timeout))),
            "inputs": [{"stdin": data.decode("utf-8"), "nonce": nonce} for data, nonce in inputs],
        }
        if memory_mib != DEFAULT_RUN_MEMORY:
            payload["memory_mib"] = memory_mib
        fallback_count = 0
        if isolate_on_crash:
            payload["isolate_on_crash"] = True
            fallback_count = len(json.loads(inputs[0][0]))
        try:
            with requests.Session() as session:
                session.trust_env = False
                headers = {"Authorization": "Bearer " + self.token}
                trace = request_id.get()
                if trace:
                    headers["X-Request-ID"] = trace
                with session.post(self.url, headers=headers, json=payload,
                                  timeout=(3, 50 + 17 * (len(inputs) + fallback_count)),
                                  allow_redirects=False) as response:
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
    required = {"language", "source", "function", "timeout", "inputs"}
    optional = {"memory_mib", "isolate_on_crash"}
    if not isinstance(data, dict) or not required <= data.keys() <= required | optional:
        raise ValueError("Invalid execution request")
    language, source, function, timeout, inputs = (data[key] for key in
        ("language", "source", "function", "timeout", "inputs"))
    if (not isinstance(language, str) or language not in LANGUAGES
            or not isinstance(source, str) or len(source.encode()) > 512 * 1024
            or type(function) is not bool or type(timeout) is not int or not 1 <= timeout <= 10
            or not isinstance(inputs, list) or not 1 <= len(inputs) <= MAX_INPUTS):
        raise ValueError("Invalid execution fields")
    memory_mib = data.get("memory_mib", DEFAULT_RUN_MEMORY)
    isolate_on_crash = data.get("isolate_on_crash", False)
    if (type(memory_mib) is not int or not 64 <= memory_mib <= 512
            or type(isolate_on_crash) is not bool or (isolate_on_crash and (not function or len(inputs) != 1))):
        raise ValueError("Invalid execution profile")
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
        if isolate_on_crash:
            cases = json.loads(item["stdin"])
            if not isinstance(cases, list) or not 1 <= len(cases) <= MAX_INPUTS or any(
                not isinstance(case, dict) or set(case) != {"input"} for case in cases
            ):
                raise ValueError("Invalid function batch")
        decoded.append((item["stdin"].encode(), nonce))
    return language, source, decoded, {"function": function, "timeout": timeout,
                                      **{key: data[key] for key in optional if key in data}}


def encode_runs(runs):
    for status, out, err, phase in runs:
        if len(out) + len(err) > OUTPUT_LIMIT:
            yield 125, "", base64.b64encode(b"Output exceeded 1 MiB").decode(), "output_limit"
        else:
            yield status, base64.b64encode(out).decode(), base64.b64encode(err).decode(), phase
