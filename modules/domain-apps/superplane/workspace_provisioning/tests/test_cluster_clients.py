"""Exercise initial discovery through the real Kubernetes SDK auth machinery."""

import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from kubernetes.client.rest import RESTClientObject
from urllib3.response import HTTPResponse

from workspace_provisioning.cluster_clients import kubernetes_client


class KubernetesDiscoveryAuthenticationTests(unittest.TestCase):
    def test_first_discovery_request_is_authenticated_and_refreshes(self):
        observed = []
        tokens = []

        def checked(argv):
            self.assertEqual(argv[:3], ["aws", "eks", "get-token"])
            token = "k8s-aws-v1.test-token-" + str(len(tokens))
            tokens.append(token)
            return json.dumps({"status": {"token": token}})

        def get(rest, url, headers=None, **kwargs):
            # An anonymous request must fail the test before discovery proceeds.
            self.assertTrue(tokens, "discovery attempted before token initialization")
            self.assertEqual(headers.get("authorization"), "Bearer " + tokens[-1])
            observed.append((url, headers["authorization"]))
            if url.endswith("/version"):
                body = {"major": "1", "minor": "35", "gitVersion": "v1.35.0"}
            elif url.endswith("/apis"):
                body = {"kind": "APIGroupList", "groups": []}
            elif url.endswith("/api/v1"):
                body = {
                    "kind": "APIResourceList",
                    "groupVersion": "v1",
                    "resources": [
                        {
                            "name": "namespaces",
                            "kind": "Namespace",
                            "namespaced": False,
                            "verbs": ["get", "list"],
                        }
                    ],
                }
            elif url.endswith("/api"):
                body = {"kind": "APIVersions", "versions": ["v1"]}
            else:
                self.fail("unexpected discovery request: " + url)
            return HTTPResponse(body=json.dumps(body).encode(), status=200)

        with TemporaryDirectory() as directory:
            process = SimpleNamespace(
                directory=Path(directory), verify=lambda: None, checked=checked
            )
            outputs = {
                "cluster_endpoint": "https://workspace.invalid",
                "cluster_certificate_authority_data": base64.b64encode(
                    b"test-ca"
                ).decode(),
                "aws_region": "us-west-2",
                "cluster_name": "test-workspace",
            }
            dynamic = kubernetes_client(process, outputs, name="workspace")
            try:
                self.assertEqual(
                    tokens, []
                )  # Discovery stays deferred until grants exist.
                with patch.object(RESTClientObject, "GET", get):
                    namespace = dynamic.resources.get(
                        api_version="v1", kind="Namespace"
                    )
                    self.assertEqual(namespace.kind, "Namespace")
                self.assertTrue(observed[0][0].endswith("/version"))
                self.assertGreater(len(observed), 1)
                self.assertEqual(len({header for _, header in observed}), len(observed))
                self.assertTrue(dynamic.client.configuration.verify_ssl)
                self.assertIsNone(dynamic.client.configuration.proxy)
            finally:
                dynamic.client.close()

    def test_token_failure_stops_before_any_discovery_request(self):
        with TemporaryDirectory() as directory:

            def checked(argv):
                raise RuntimeError("token unavailable")

            process = SimpleNamespace(
                directory=Path(directory), verify=lambda: None, checked=checked
            )
            outputs = {
                "cluster_endpoint": "https://workspace.invalid",
                "cluster_certificate_authority_data": base64.b64encode(
                    b"test-ca"
                ).decode(),
                "aws_region": "us-west-2",
                "cluster_name": "test-workspace",
            }
            dynamic = kubernetes_client(process, outputs, name="workspace")
            try:
                with patch.object(RESTClientObject, "GET") as get:
                    with self.assertRaisesRegex(RuntimeError, "token unavailable"):
                        dynamic.resources
                    get.assert_not_called()
            finally:
                dynamic.client.close()
