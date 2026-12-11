import json
import unittest
from unittest.mock import Mock

from backend.sandbox import IMAGE, docker_create_config
from docker_policy import DockerPolicy, Rejected, SCOPE_LABEL, json_bytes, parse_json
from tests.audit_sandbox import rejected_profiles


class DockerPolicyTest(unittest.TestCase):
    def setUp(self):
        self.request = Mock(return_value=(201, b"{}", "application/json"))
        self.image = "sha256:" + "1" * 64
        self.policy = DockerPolicy(self.image, "test-scope", "runc", "1.54", self.request)
        self.profile = docker_create_config(self.policy.api, IMAGE, "run", runtime="runc")

    def test_docker_sdk_wire_representation_pins_image_and_scope(self):
        # create_container_from_config serializes the actual SDK wire request.
        api = self.policy.api

        def post(_url, *, data, **_options):
            return self.policy.dispatch("POST", "/v1.54/containers/create", data.encode())

        api._post = Mock(side_effect=post)
        api._result = Mock(side_effect=lambda response, _decode: response)
        self.assertEqual(api.create_container_from_config(self.profile)[0], 201)
        method, path, payload = self.request.call_args.args
        self.assertEqual((method, path), ("POST", "/v1.54/containers/create"))
        forwarded = json.loads(payload)
        self.assertEqual(forwarded["Image"], self.image)
        self.assertEqual(forwarded["Labels"][SCOPE_LABEL], "test-scope")
        self.assertEqual(forwarded["HostConfig"], self.profile["HostConfig"])

    def test_altered_profiles_are_rejected_before_reaching_docker(self):
        for field, candidate in rejected_profiles(self.profile):
            with self.subTest(field=field), self.assertRaises(Rejected):
                self.policy.dispatch("POST", "/v1.54/containers/create", json_bytes(candidate))
        self.request.assert_not_called()

    def test_scope_and_image_are_required_for_container_and_exec_operations(self):
        container = "c" * 64
        process = "e" * 64
        exec_inspection = (200, json_bytes({"ContainerID": container}), "application/json")
        for image, scope in ((self.image, "other-scope"), ("sha256:" + "2" * 64, "test-scope")):
            self.request.reset_mock()
            self.request.side_effect = [exec_inspection, (200, json_bytes({
                "Id": container, "Image": image,
                "Config": {"Labels": {"created_by": "examide.execution", SCOPE_LABEL: scope}},
            }), "application/json")]
            with self.assertRaises(Rejected):
                self.policy.dispatch("POST", f"/v1.54/exec/{process}/start", b'{"Detach":false,"Tty":false}')
            self.assertEqual([call.args[0] for call in self.request.call_args_list], ["GET", "GET"])

    def test_alternate_routes_and_ambiguous_json_are_rejected(self):
        for path in ("/v1.54/containers/json", "/v1.54/images/json", "/v1.54/%63ontainers/create",
                     "/v1.54/containers/create?name=custom"):
            with self.subTest(path=path), self.assertRaises(Rejected):
                self.policy.dispatch("POST", path, json_bytes(self.profile))
        with self.assertRaises(ValueError):
            parse_json(b'{"Image":"one","Image":"two"}')
        self.request.assert_not_called()
