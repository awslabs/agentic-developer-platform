"""Real Kubernetes discovery and botocore signing with synthetic scoped credentials."""

import base64
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import boto3
import botocore.session
from botocore.credentials import Credentials
from kubernetes.client.rest import RESTClientObject
from urllib3.response import HTTPResponse

from workspace_provisioning.cluster_clients import kubernetes_client

OUTPUTS = {
    "cluster_endpoint": "https://workspace.invalid",
    "cluster_certificate_authority_data": base64.b64encode(b"test-ca").decode(),
    "aws_region": "us-west-2",
    "cluster_name": "test-workspace",
}


def process(directory):
    session = botocore.session.get_session()
    session._credentials = Credentials(
        "offline-key", "offline-secret", "offline-session"
    )
    session._credentials._expiry_time = datetime.now(UTC) + timedelta(hours=1)
    return SimpleNamespace(
        directory=Path(directory),
        verify=Mock(),
        checked=Mock(side_effect=AssertionError("AWS CLI must not run")),
        session=boto3.Session(botocore_session=session),
    )


class KubernetesDiscoveryAuthenticationTests(unittest.TestCase):
    def test_first_discovery_request_is_authenticated_and_reuses_scoped_token(self):
        observed = []

        def get(rest, url, headers=None, **kwargs):
            token = headers.get("authorization", "")
            self.assertTrue(token.startswith("Bearer k8s-aws-v1."))
            encoded = token.split("k8s-aws-v1.")[1]
            signed = urlparse(
                base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
            )
            query = parse_qs(signed.query)
            self.assertEqual(signed.hostname, "sts.us-west-2.amazonaws.com")
            self.assertEqual(query["Action"], ["GetCallerIdentity"])
            self.assertIn("x-k8s-aws-id", query["X-Amz-SignedHeaders"][0])
            self.assertIn("/us-west-2/sts/", query["X-Amz-Credential"][0])
            self.assertEqual(query["X-Amz-Expires"], ["60"])
            observed.append((url, token))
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
            runner = process(directory)
            dynamic = kubernetes_client(runner, OUTPUTS, name="workspace")
            try:
                with patch.object(RESTClientObject, "GET", get):
                    namespace = dynamic.resources.get(
                        api_version="v1", kind="Namespace"
                    )
                    self.assertEqual(namespace.kind, "Namespace")
                self.assertTrue(observed[0][0].endswith("/version"))
                self.assertGreater(len(observed), 1)
                self.assertEqual(len({header for _, header in observed}), 1)
                self.assertGreaterEqual(runner.verify.call_count, len(observed))
                runner.checked.assert_not_called()
                runner.verify.side_effect = RuntimeError("authority revoked")
                with self.assertRaisesRegex(RuntimeError, "authority revoked"):
                    dynamic.client.configuration.get_api_key_with_prefix(
                        "authorization"
                    )
            finally:
                dynamic.client.close()

    def test_missing_credentials_stop_before_discovery(self):
        with TemporaryDirectory() as directory:
            runner = process(directory)
            runner.session.get_credentials = Mock(
                side_effect=RuntimeError("token unavailable")
            )
            dynamic = kubernetes_client(runner, OUTPUTS, name="workspace")
            try:
                with patch.object(RESTClientObject, "GET") as get:
                    with self.assertRaisesRegex(RuntimeError, "token unavailable"):
                        dynamic.resources
                    get.assert_not_called()
            finally:
                dynamic.client.close()

    def test_token_refreshes_before_session_credentials_expire(self):
        with TemporaryDirectory() as directory:
            runner = process(directory)
            now = datetime.now(UTC)
            runner.session.get_credentials()._expiry_time = now + timedelta(minutes=3)
            dynamic = kubernetes_client(runner, OUTPUTS, name="workspace")
            try:
                config = dynamic.client.configuration
                with patch.object(
                    runner.session, "client", wraps=runner.session.client
                ) as clients:
                    with patch(
                        "workspace_provisioning.cluster_clients.datetime"
                    ) as clock:
                        clock.now.return_value = now
                        config.refresh_api_key_hook(config)
                        config.refresh_api_key_hook(config)
                        self.assertEqual(clients.call_count, 1)
                        clock.now.return_value = now + timedelta(minutes=2, seconds=1)
                        config.refresh_api_key_hook(config)
                        self.assertEqual(clients.call_count, 2)
            finally:
                dynamic.client.close()
