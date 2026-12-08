"""Verify the live policy and sandbox from the disposable Compose runner."""

from copy import deepcopy

import docker
import requests

from backend.sandbox import IMAGE, MIB, Sandbox, configured_runtime, docker_create_config
from docker_policy import SCOPE_LABEL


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

    for phase, memory in (("run", 64), ("run", 128), ("run", 512), ("compile", 512)):
        with sandbox.container(phase, memory if phase == "run" else 128) as container:
            container.reload()
            attrs = container.attrs
            host = attrs["HostConfig"]
            config = attrs["Config"]
            assert attrs["Image"].startswith("sha256:")
            assert config["User"] == "10001:10001"
            assert config["Labels"]["created_by"] == "examide.execution"
            assert config["Labels"][SCOPE_LABEL]
            assert host["Runtime"] == configured_runtime()
            assert host["NetworkMode"] == "none"
            assert host["ReadonlyRootfs"] and host["AutoRemove"] and host["Init"]
            assert not any(host.get(key) for key in ("Privileged", "Binds", "Mounts", "CapAdd"))
            assert all(mount["Type"] == "tmpfs" and mount["Destination"] in {"/tmp", "/work"}
                       for mount in attrs.get("Mounts", []))
            assert host["CapDrop"] == ["ALL"]
            assert "no-new-privileges:true" in host["SecurityOpt"]
            assert set(host["Tmpfs"]) == {"/tmp", "/work"}
            assert "noexec" in host["Tmpfs"]["/tmp"]
            assert host["PidsLimit"] == 64 and host["CpuQuota"] == host["CpuPeriod"] == 100000
            assert host["Memory"] == host["MemorySwap"] == memory * MIB
            assert {item["Name"] for item in host["Ulimits"]} == {"nofile", "core", "fsize"}
            status, stdout, stderr = sandbox.exec(container, ["cat"], b"policy-audit\n")
            assert (status, stdout, stderr) == (0, b"policy-audit\n", b"")
        try:
            api.inspect_container(container.id)
        except docker.errors.NotFound:
            pass
        else:
            raise AssertionError("The audited container was left behind")
    print("23 denied profiles, restricted listing, four resource profiles, exec streaming and cleanup verified.")


if __name__ == "__main__":
    audit()
