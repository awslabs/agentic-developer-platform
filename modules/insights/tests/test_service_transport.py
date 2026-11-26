"""Signed collection and delegated export calls use their admitted authority."""

import io
import pathlib
import sys
import unittest

from botocore.credentials import Credentials

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT.parent), str(ROOT / "worker")]
from continuous_runtime import ServiceGateway, configured_service_gateway


class ServiceTransportTest(unittest.TestCase):
    def test_requests_are_signed_for_the_selected_route(self):
        requests = []

        def open_request(request, timeout):
            requests.append(request)
            return io.BytesIO(b"{}")

        gateway = ServiceGateway(
            "https://service.example/dev", "us-east-1",
            export_base_url="https://service.example/dev/agent",
            opener=open_request, credentials=Credentials("fixture-key", "fixture-secret"),
        )
        gateway.selections("cell-a")
        gateway.call("GET", "/service/v1/insights/export?product_id=product-a")
        gateway.call("GET", "/internal/v1/insights/usage-export?product_id=product-a")
        self.assertEqual([request.full_url for request in requests], [
            "https://service.example/dev/internal/v1/collection-jobs/insights-selections?cell_id=cell-a",
            "https://service.example/dev/agent/service/v1/insights/export?product_id=product-a",
            "https://service.example/dev/internal/v1/insights/usage-export?product_id=product-a",
        ])
        for request in requests:
            self.assertTrue(request.get_header("Authorization").startswith("AWS4-HMAC-SHA256 "))
            self.assertIn("/us-east-1/execute-api/aws4_request", request.get_header("Authorization"))

    def test_enabling_collection_does_not_fall_back_to_public_user_url(self):
        environment = {"AWS_REGION": "us-east-1", "INSIGHTS_SOURCE_REFRESH_ENABLED": "true",
                       "INSIGHTS_GATEWAY_URL": "https://public.example/api"}
        with self.assertRaisesRegex(ValueError, "INSIGHTS_SERVICE_GATEWAY_URL"):
            configured_service_gateway(environment)
        environment["INSIGHTS_SERVICE_GATEWAY_URL"] = "https://service.example/dev"
        environment["INSIGHTS_NATIVE_REFRESH_ENABLED"] = "true"
        with self.assertRaisesRegex(ValueError, "INSIGHTS_EXPORT_GATEWAY_URL"):
            configured_service_gateway(environment)
        environment["INSIGHTS_EXPORT_GATEWAY_URL"] = "https://service.example/dev/agent"
        gateway = configured_service_gateway(environment)
        self.assertEqual(gateway.base_url, "https://service.example/dev")
        self.assertEqual(gateway.export_base_url, "https://service.example/dev/agent")

    def test_disabled_collection_requires_no_new_authority(self):
        self.assertIsNone(configured_service_gateway({}))

    def test_unconfigured_export_fails_before_credentials_or_network(self):
        gateway = ServiceGateway("https://service.example/dev", "us-east-1")
        with self.assertRaisesRegex(ValueError, "export authority is not configured"):
            gateway.call("GET", "/service/v1/insights/export")

    def test_export_authority_rejects_credentials_and_unprotected_transport(self):
        for url in ("http://service.example", "https://user:secret@service.example", "https://service.example?token=x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                ServiceGateway("https://service.example/dev", "us-east-1", export_base_url=url)


if __name__ == "__main__":
    unittest.main()
