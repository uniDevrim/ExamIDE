"""The runner's Docker API allowlist. The Docker socket lives in this service."""

import http.client
import json
import logging
import os
import re
import socket
import threading
from contextlib import closing, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs

import docker

from backend.sandbox import (
    IMAGE, LABEL, MAX_RUN_MEMORY, MIB, MIN_RUN_MEMORY, configured_runtime, docker_create_config,
)

SOCKET_PATH = "/var/run/docker.sock"
SCOPE_LABEL = "examide.policy.scope"
ID = r"[0-9a-f]{64}"
RESOURCE = re.compile(rf"/(containers|exec)/({ID})(/json|/start|/exec)?")
VERSION = re.compile(r"/v1\.\d{2,3}(?=/)")
NONCE_ENV = re.compile(r"EXAMIDE_NONCE=[0-9a-f]{32}")
REQUEST_LIMIT = 16 * 1024


class Rejected(Exception):
    def __init__(self, status=403, message="Docker operation is outside the ExamIDE policy"):
        super().__init__(message)
        self.status = status


def json_bytes(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def parse_json(data):
    def unique_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return result

    return json.loads(data, object_pairs_hook=unique_keys)


class UnixHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(40)
        self.sock.connect(SOCKET_PATH)


class DockerPolicy:
    def __init__(self, image_id, scope, runtime, api_version, request):
        if not re.fullmatch(rf"sha256:{ID}", image_id) or not scope:
            raise ValueError("The Docker policy requires an immutable image ID and a scope")
        self.image_id = image_id
        self.scope = scope
        self.request = request
        self.api = docker.APIClient(base_url="http://localhost:2375", version=api_version)
        self.runtime = runtime

    def approved_create(self, payload):
        if not isinstance(payload, dict) or payload.get("Image") != IMAGE:
            raise Rejected()
        host = payload.get("HostConfig")
        memory = host.get("Memory") if isinstance(host, dict) else None
        if type(memory) is not int or memory % MIB or not MIN_RUN_MEMORY <= memory // MIB <= MAX_RUN_MEMORY:
            raise Rejected()
        profile = docker_create_config(self.api, IMAGE, "run", memory // MIB, runtime=self.runtime)
        if json_bytes(payload) != json_bytes(profile):
            compile_profile = docker_create_config(self.api, IMAGE, "compile", runtime=self.runtime)
            if json_bytes(payload) != json_bytes(compile_profile):
                raise Rejected()
            profile = compile_profile
        profile["Image"] = self.image_id
        profile["Labels"][SCOPE_LABEL] = self.scope
        return json_bytes(profile)

    def dispatch(self, method, target, body):
        path, delim, query = target.partition("?")
        version = VERSION.match(path)
        route = path[version.end():] if version else path
        if method == "GET" and not body and not delim and route in {"/version", "/_ping"}:
            status, data, content_type = self.request("GET", path)
            if status == 200 and route == "/version":
                data = json_bytes({"ApiVersion": json.loads(data)["ApiVersion"]})
            return status, data, content_type
        if not version:
            raise Rejected()
        if method == "POST" and route == "/containers/create" and not delim:
            return self.request(method, path, self.approved_create(parse_json(body)))

        match = RESOURCE.fullmatch(route)
        if not match:
            raise Rejected()
        resource, identifier, action = match.groups()
        operation = method, resource, action
        inspect = operation in {("GET", "containers", "/json"), ("GET", "exec", "/json")}
        start = operation in {("POST", "containers", "/start"), ("POST", "exec", "/start")}
        remove = operation == ("DELETE", "containers", None)
        exec_create = operation == ("POST", "containers", "/exec")
        if not (inspect or start or remove or exec_create):
            raise Rejected()
        force_remove = remove and parse_qs(query, keep_blank_values=True) in (
            {"force": ["1"]}, {"force": ["True"]},
            {"force": ["True"], "v": ["False"], "link": ["False"]},
        )
        if delim and not force_remove:
            raise Rejected()
        upgrading = start and resource == "exec"
        exec_inspection = None
        root = version.group()
        container_id = identifier
        if resource == "exec":
            exec_inspection = self.lookup(root + f"/exec/{identifier}/json")
            container_id = json.loads(exec_inspection[1]).get("ContainerID")
            if not isinstance(container_id, str) or not re.fullmatch(ID, container_id):
                raise Rejected()
        container = self.lookup(root + f"/containers/{container_id}/json")
        details = json.loads(container[1])
        labels = details.get("Config", {}).get("Labels") or {}
        if (details["Id"] != container_id or details.get("Image") != self.image_id
                or labels.get("created_by") != LABEL or labels.get(SCOPE_LABEL) != self.scope):
            raise Rejected()
        if exec_create:
            body = self.approved_exec(parse_json(body), container_id)
        elif upgrading:
            if json_bytes(parse_json(body)) != b'{"Detach":false,"Tty":false}':
                raise Rejected()
            return SimpleNamespace(path=path, body=b'{"Detach":false,"Tty":false}')
        elif body:
            raise Rejected()
        if inspect:
            return exec_inspection if resource == "exec" else container
        return self.request(method, path + ("?force=1" if force_remove else ""), body)

    def lookup(self, path):
        result = self.request("GET", path)
        if result[0] == 404:
            raise Rejected(404, "Sandbox resource no longer exists")
        if result[0] != 200:
            raise Rejected(502, "Could not validate Docker resource")
        return result

    @staticmethod
    def approved_exec(payload, container_id):
        if not isinstance(payload, dict):
            raise Rejected()
        command = payload.get("Cmd")
        environment = payload.get("Env")
        if (not isinstance(command, list) or not 1 <= len(command) <= 32
                or any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in command)):
            raise Rejected()
        if environment is not None and (
            not isinstance(environment, list) or len(environment) != 1
            or not isinstance(environment[0], str) or not NONCE_ENV.fullmatch(environment[0])
        ):
            raise Rejected()
        approved = {
            "Container": container_id, "User": "", "Privileged": False, "Tty": False,
            "AttachStdin": True, "AttachStdout": True, "AttachStderr": True,
            "Cmd": command,
        }
        if environment is not None:
            approved["Env"] = environment
        if json_bytes(payload) != json_bytes(approved):
            raise Rejected()
        return json_bytes(approved)


def docker_request(method, path, body=b""):
    with closing(UnixHTTPConnection("localhost")) as upstream:
        upstream.request(method, path, body or None, {"Content-Type": "application/json"} if body else {})
        response = upstream.getresponse()
        return response.status, response.read(), response.getheader("Content-Type", "application/json")


def relay(source, destination):
    try:
        while data := source.recv(65536):
            destination.sendall(data)
    except OSError:
        pass
    finally:
        with suppress(OSError):
            destination.shutdown(socket.SHUT_WR)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    rbufsize = 0
    timeout = 40

    def do_GET(self):
        self.handle_request()

    do_POST = do_DELETE = do_GET

    def handle_request(self):
        self.close_connection = True
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1:
                raise Rejected(400, "Invalid request framing")
            length = int(lengths[0]) if lengths else 0
            if not 0 <= length <= REQUEST_LIMIT:
                raise Rejected(413, "Docker request is too large")
            body = bytearray()
            while len(body) < length:
                chunk = self.rfile.read(length - len(body))
                if not chunk:
                    raise Rejected(400, "Incomplete Docker request")
                body.extend(chunk)
            result = self.server.policy.dispatch(self.command, self.path, bytes(body))
        except Rejected as exc:
            return self.respond(exc.status, json_bytes({"message": str(exc)}), "application/json")
        except (ValueError, RecursionError):
            return self.respond(400, b'{"message":"Invalid Docker request"}', "application/json")
        except (OSError, http.client.HTTPException):
            return self.respond(502, b'{"message":"Docker engine unavailable"}', "application/json")
        if isinstance(result, tuple):
            self.respond(*result)
        else:
            self.upgrade(result.path, result.body)

    def respond(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def upgrade(self, path, body):
        with closing(UnixHTTPConnection("localhost")) as upstream:
            try:
                upstream.request("POST", path, body, {
                    "Content-Type": "application/json", "Connection": "Upgrade", "Upgrade": "tcp",
                })
                with upstream.sock.makefile("rb", buffering=0) as stream:
                    status = stream.readline(8192)
                    for _ in range(50):
                        if stream.readline(8192) == b"\r\n":
                            break
                    else:
                        raise OSError("Invalid upstream upgrade headers")
                if not status.startswith(b"HTTP/1.1 101 "):
                    raise OSError("Upstream did not upgrade")
            except (OSError, http.client.HTTPException):
                return self.respond(502, b'{"message":"Docker exec stream unavailable"}', "application/json")
            self.send_response(101)
            self.send_header("Connection", "Upgrade")
            self.send_header("Upgrade", "tcp")
            self.send_header("Content-Type", "application/vnd.docker.raw-stream")
            self.end_headers()
            input_thread = threading.Thread(target=relay, args=(self.connection, upstream.sock), daemon=True)
            input_thread.start()
            relay(upstream.sock, self.connection)
            with suppress(OSError):
                self.connection.shutdown(socket.SHUT_RD)
            input_thread.join(timeout=1)

    def log_message(self, _format, *_args):
        pass


def main():
    status, response, _ = docker_request("GET", "/version")
    if status != 200:
        raise RuntimeError("Could not discover Docker API version")
    api_version = json.loads(response)["ApiVersion"]
    image_ref = os.getenv("EXAMIDE_GRADER_IMAGE_REF", IMAGE)
    if not re.fullmatch(rf"{IMAGE}(?::[A-Za-z0-9_.-]+)?", image_ref):
        raise ValueError("Invalid local grader image reference")
    status, response, _ = docker_request("GET", f"/v{api_version}/images/{image_ref}/json")
    if status != 200:
        raise RuntimeError(f"Build {IMAGE} before starting the policy proxy")
    image_id = json.loads(response)["Id"]
    expected_id = os.getenv("EXAMIDE_GRADER_IMAGE_ID")
    if expected_id and image_id != expected_id:
        raise RuntimeError("The local grader image differs from the configured digest")
    scope = os.getenv("EXAMIDE_POLICY_SCOPE", "examide")
    runtime = configured_runtime()
    logging.basicConfig(level=logging.INFO)
    logging.info("Docker policy pinned %s to %s with runtime %s in scope %s", IMAGE, image_id, runtime, scope)
    with ThreadingHTTPServer(("0.0.0.0", 2375), Handler) as server:
        server.policy = DockerPolicy(image_id, scope, runtime, api_version, docker_request)
        server.serve_forever()


if __name__ == "__main__":
    main()
