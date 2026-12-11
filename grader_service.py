"""Gunicorn entry point for the private execution worker."""

import atexit
import os
import secrets

from flask import Flask, jsonify, request

from backend.grader_transport import BODY_LIMIT, decode_request, encode_runs
from backend.sandbox import OutputLimitExceeded, Sandbox, SandboxUnavailable
from backend.telemetry import install as install_telemetry


def create_runner(sandbox, token):
    if len(token) < 32:
        raise ValueError("EXAMIDE_GRADER_TOKEN must be at least 32 characters")
    app = Flask(__name__)
    install_telemetry(app, trust_proxy=True)
    app.config["MAX_CONTENT_LENGTH"] = BODY_LIMIT

    def authorized():
        authorization = request.headers.get("Authorization", "")
        return secrets.compare_digest(authorization.encode(), ("Bearer " + token).encode())

    @app.get("/healthz")
    def health():
        try:
            if not sandbox.connect().ping():
                return "", 503
        except Exception:
            return "", 503
        return "", 204

    @app.get("/metrics")
    def metrics():
        if not authorized():
            return jsonify(error="Unauthorized"), 401
        return jsonify(sandbox.metrics())

    @app.post("/execute")
    def execute():
        if not authorized():
            return jsonify(error="Unauthorized"), 401
        try:
            language, source, inputs, options = decode_request(request.get_json(silent=True))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        try:
            runs = sandbox.execute(language, source, inputs, **options)
        except OutputLimitExceeded:
            return jsonify(error="Compiler output exceeded its limit"), 422
        except SandboxUnavailable:
            return jsonify(error="Execution service unavailable"), 503
        except Exception:
            app.logger.exception("Runner could not execute a job")
            return jsonify(error="Execution service unavailable"), 503
        return jsonify(runs=list(encode_runs(runs)))

    return app


def app():
    sandbox = Sandbox()
    runner = create_runner(sandbox, os.getenv("EXAMIDE_GRADER_TOKEN", ""))
    runner.extensions["examide_sandbox"] = sandbox
    sandbox.start()
    atexit.register(sandbox.close)
    return runner


def worker_exit(_server, worker):
    # Shut the pool down before Python joins the refill executor's worker threads at exit.
    sandbox = getattr(worker.wsgi, "extensions", {}).get("examide_sandbox")
    if sandbox is not None:
        sandbox.close()
