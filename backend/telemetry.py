"""Correlate requests and execution spans without logging student identifiers."""

import json
import logging
import re
import secrets
import time
from contextvars import ContextVar

from flask import g, request

request_id = ContextVar("request_id", default=None)


def log(event, **fields):
    logging.getLogger("gunicorn.error").info(json.dumps({
        "event": event, "request_id": request_id.get(), **fields,
    }))


def install(app, *, trust_proxy=False):
    @app.before_request
    def start_request():
        supplied = request.headers.get("X-Request-ID", "")
        accepted = trust_proxy and re.fullmatch(r"[0-9a-f]{32}", supplied)
        g.request_trace = request_id.set(supplied if accepted else secrets.token_hex(16))
        g.request_started = time.perf_counter()

    @app.after_request
    def finish_request(response):
        response.headers["X-Request-ID"] = request_id.get()
        if request.endpoint != "health":
            log("http_request", endpoint=request.endpoint, method=request.method, status=response.status_code,
                elapsed_ms=round((time.perf_counter() - g.request_started) * 1000, 2))
        return response

    @app.teardown_request
    def release_request(_error):
        token = g.pop("request_trace", None)
        if token is not None:
            request_id.reset(token)
