"""Verify the live policy and sandbox from the disposable Compose runner."""

from copy import deepcopy
from contextlib import contextmanager
from unittest.mock import patch

import docker
import requests

from backend.sandbox import DEFAULT_RUN_MEMORY, IMAGE, LANGUAGES, MIB, Sandbox, configured_runtime, docker_create_config
from docker_policy import SCOPE_LABEL
from tests.live_smoke import FUNCTION, STDIN

TIMEOUT = {
    "python": "import time\ntime.sleep(3)",
    "cpp": "#include <thread>\n#include <chrono>\nint main() { std::this_thread::sleep_for(std::chrono::seconds(3)); }",
    "csharp": "System.Threading.Thread.Sleep(3000);",
}

LARGE_OUTPUT = {
    "python": 'print("x" * 1100000)',
    "cpp": '#include <iostream>\nint main() { std::cout << std::string(1100000, \'x\'); }',
    "csharp": "System.Console.Write(new string('x', 1100000));",
}


def rejected_profiles(profile):
    for field, value in (
        ("Privileged", True), ("Binds", ["/tmp:/outside:ro"]), ("Mounts", [{"Type": "volume"}]),
        ("NetworkMode", "host"), ("PidMode", "host"), ("IpcMode", "host"), ("UsernsMode", "host"),
        ("CapAdd", ["SYS_ADMIN"]), ("CapDrop", []), ("SecurityOpt", []), ("ReadonlyRootfs", False),
        ("PidsLimit", 0), ("Memory", 0), ("MemorySwap", 0), ("CpuQuota", 0), ("Ulimits", []),
        ("Runtime", "other"), ("Tmpfs", {}), ("PortBindings", {}),
    ):
        candidate = deepcopy(profile)
        candidate["HostConfig"][field] = value
        yield field, candidate
    yield "Image", {**profile, "Image": "unapproved-test-image"}
    yield "User", {**profile, "User": "0:0"}
    yield "Entrypoint", {**profile, "Entrypoint": ["true"]}
    yield "Labels", {**profile, "Labels": {}}


def audit():
    sandbox = Sandbox()
    client = sandbox.connect()
    api = client.api
    profile = docker_create_config(api, IMAGE, "run")
    if not client.ping():
        raise AssertionError("Docker policy ping failed")
    for name, candidate in rejected_profiles(profile):
        try:
            api.create_container_from_config(candidate)
        except docker.errors.APIError as error:
            if error.response.status_code != 403:
                raise AssertionError(f"{name} failed outside the policy") from error
        else:
            raise AssertionError(f"The policy accepted {name}")
    path = api.base_url + f"/v{api.api_version}/containers/json"
    response = requests.get(path, timeout=3)
    if response.status_code != 403:
        raise AssertionError("Docker container listing is available through the policy")

    def inspect(container, memory):
        container.reload()
        attrs = container.attrs
        host = attrs["HostConfig"]
        config = attrs["Config"]
        checks = {
            "pinned image": attrs["Image"].startswith("sha256:"),
            "unprivileged UID": config["User"] == "10001:10001",
            "execution label": config["Labels"]["created_by"] == "examide.execution",
            "project scope": bool(config["Labels"][SCOPE_LABEL]),
            "configured runtime": host["Runtime"] == configured_runtime(),
            "network isolation": host["NetworkMode"] == "none",
            "read-only root": host["ReadonlyRootfs"],
            "auto-remove": host["AutoRemove"],
            "process reaper": host["Init"],
            "privileged flag off": not host["Privileged"],
            "no binds": not host.get("Binds"),
            "no Docker mounts": not host.get("Mounts"),
            "tmpfs mounts only": all(m["Type"] == "tmpfs" and m["Destination"] in {"/tmp", "/work"}
                                     for m in attrs.get("Mounts", [])),
            "no added capabilities": not host.get("CapAdd"),
            "all capabilities dropped": host["CapDrop"] == ["ALL"],
            "no new privileges": "no-new-privileges:true" in host["SecurityOpt"],
            "scratch paths": set(host["Tmpfs"]) == {"/tmp", "/work"},
            "scratch capacity": all("size=" in options for options in host["Tmpfs"].values()),
            "temporary files non-executable": "noexec" in host["Tmpfs"]["/tmp"],
            "PID limit": host["PidsLimit"] == 64,
            "CPU quota": host["CpuQuota"] == host["CpuPeriod"] == 100000,
            "requested memory profile": host["Memory"] == memory * MIB,
            "swap disabled": host["MemorySwap"] == host["Memory"],
            "ulimit set": {item["Name"] for item in host["Ulimits"]} == {"nofile", "core", "fsize"},
        }
        for name, passed in checks.items():
            assert passed, name
        status, stdout, stderr = sandbox.exec(container, ["cat"], b"policy-audit\n")
        assert (status, stdout, stderr) == (0, b"policy-audit\n", b"")

    def check_removed(container):
        try:
            api.inspect_container(container.id)
        except docker.errors.NotFound:
            pass
        else:
            raise AssertionError("The audited container was left behind")

    for phase, memory in (("run", 64), ("run", 128), ("run", 512), ("compile", 512)):
        with sandbox.container(phase, memory if phase == "run" else 128) as container:
            inspect(container, memory)
        check_removed(container)
    print("23 denied profiles, restricted listing, four resource profiles, exec streaming and cleanup verified.")

    original = sandbox.container
    for language in LANGUAGES:
        containers = []

        @contextmanager
        def checked_container(phase, memory=DEFAULT_RUN_MEMORY):
            with original(phase, memory) as container:
                inspect(container, 512 if phase == "compile" else memory)
                containers.append(container)
                yield container

        with patch.object(sandbox, "container", checked_container):
            raw = sandbox.run_code(STDIN[language], language, "42\n", memory_mib=192)
            assert raw["exit_code"] == 0 and raw["stdout"].strip() == "42" and not raw["stderr"], raw
            timeout = sandbox.run_code(TIMEOUT[language], language, timeout=1, memory_mib=192)
            assert timeout["exit_code"] == 124, timeout
            limited = sandbox.run_code(LARGE_OUTPUT[language], language, memory_mib=192)
            assert limited["exit_code"] == 125 and "1 MiB" in limited["stderr"], limited
            question = {"function_name": "plus_one", "parameters": [{"name": "n", "type": "int"}],
                        "return_type": "int", "memory-limit": 192}
            cases = [{"input": [17], "expected": 18, "visible": True},
                     {"input": [23], "expected": "private-audit-expectation", "visible": False}]
            execute = sandbox.execute

            def inspect_inputs(lang, source, inputs, **options):
                assert "private-audit-expectation" not in source
                assert all(b"private-audit-expectation" not in stdin for stdin, _ in inputs)
                return execute(lang, source, inputs, **options)

            with patch.object(sandbox, "execute", inspect_inputs):
                verdicts = sandbox.grade(FUNCTION[language], language, question, cases, final=True)
            assert verdicts[0]["passed"] and verdicts[0]["stdout"].strip() == "diagnostic", verdicts
            assert verdicts[1]["error_type"] == "wrong_answer" and verdicts[1]["actual"] == 24, verdicts
        assert len({container.id for container in containers}) == len(containers)
        for container in containers:
            check_removed(container)
        print(f"{language}: 24 profile checks plus stdin, deadline, output cap, private expectation boundary, "
              "host verdict and cleanup")


if __name__ == "__main__":
    audit()
