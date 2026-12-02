"""Offline EKS identity and namespace evidence for external registration."""

import asyncio
import base64
import ssl
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from app.schemas.existing_cluster_registration import ExistingClusterRegistrationRequest
from app.services import existing_cluster_target as target
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException


def request():
    return ExistingClusterRegistrationRequest(
        operation_id=uuid.uuid4(),
        name="external-inference",
        product_id="product",
        credential_reference_id=uuid.uuid4(),
        aws_account_id="123456789012",
        region="eu-west-1",
        cluster_name="example-eks",
        namespace="inference",
    )


def ca_data():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "fixture CA")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(days=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return base64.b64encode(
        certificate.public_bytes(serialization.Encoding.PEM)
    ).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault,expected,status",
    [
        (None, None, None),
        ("wrong_account", "target_identity_mismatch", 422),
        ("inactive", "target_identity_mismatch", 422),
        ("bad_ca", "target_tls_invalid", 422),
        ("missing_namespace", "namespace_missing", 422),
        ("denied_namespace", "namespace_access_denied", 422),
        ("expired_token", "namespace_access_denied", 422),
        ("api_failure", "target_unavailable", 503),
        ("api_throttled", "target_unavailable", 503),
        ("api_redirect", "target_unavailable", 503),
        ("slow_namespace", "target_unavailable", 503),
        ("wrong_uid", "namespace_identity_mismatch", 422),
    ],
)
async def test_inspect_target_uses_selected_session_and_rejects_bad_evidence(
    monkeypatch, fault, expected, status
):
    body = request()
    connection = {"scopes": {"role_arn": "arn:aws:iam::123456789012:role/example"}}
    credentials = {
        "access_key_id": "temporary-id",
        "secret_access_key": "not-a-real-secret",
        "session_token": "temporary-token",
    }
    cluster = {
        "arn": "arn:aws:eks:eu-west-1:123456789012:cluster/example-eks",
        "name": "example-eks",
        "status": "ACTIVE",
        "endpoint": "https://eks.example.invalid",
        "createdAt": datetime(2026, 1, 1, tzinfo=UTC),
        "certificateAuthority": {
            "data": ca_data() if fault != "bad_ca" else "not-a-ca"
        },
    }
    if fault == "inactive":
        cluster["status"] = "CREATING"
    identity = {
        "Account": "123456789012" if fault != "wrong_account" else "000000000000",
        "Arn": "arn:aws:sts::123456789012:assumed-role/example/fixture",
    }
    calls = []

    class AwsClient:
        def __init__(self, service):
            self.service = service

        def get_caller_identity(self):
            return identity

        def describe_cluster(self, *, name):
            assert name == body.cluster_name
            return {"cluster": cluster}

    class AwsSession:
        def __init__(self, **options):
            assert options == {
                "aws_access_key_id": "temporary-id",
                "aws_secret_access_key": "not-a-real-secret",
                "aws_session_token": "temporary-token",
                "region_name": body.region,
            }

        def client(self, service, *, region_name, config):
            assert region_name == body.region
            assert service in {"sts", "eks"}
            calls.append(service)
            return AwsClient(service)

    async def handle(inbound):
        calls.append(inbound.url.path)
        assert inbound.headers["authorization"] == "Bearer fixture-token"
        if fault == "missing_namespace":
            return httpx.Response(404)
        if fault == "denied_namespace":
            return httpx.Response(403)
        if fault == "expired_token":
            return httpx.Response(401)
        if fault == "api_failure":
            return httpx.Response(500)
        if fault == "api_throttled":
            return httpx.Response(429)
        if fault == "api_redirect":
            return httpx.Response(
                302, headers={"Location": "https://elsewhere.invalid"}
            )
        if fault == "slow_namespace":
            await asyncio.sleep(1)
        return httpx.Response(
            200,
            json={
                "metadata": {
                    "name": body.namespace,
                    "uid": "namespace-uid" if fault != "wrong_uid" else "",
                },
                "status": {"phase": "Active"},
            },
        )

    original_client = httpx.AsyncClient

    def client(**options):
        assert isinstance(options["verify"], ssl.SSLContext)
        assert options["trust_env"] is False and options["follow_redirects"] is False
        return original_client(transport=httpx.MockTransport(handle), **options)

    monkeypatch.setattr(target.boto3, "Session", AwsSession)
    monkeypatch.setattr(target.httpx, "AsyncClient", client)
    monkeypatch.setattr(
        target, "build_cluster_token", lambda name, keys, region: "fixture-token"
    )
    if fault == "slow_namespace":
        monkeypatch.setattr(
            target.settings, "superplane_registration_timeout_seconds", 0.4
        )
    if expected:
        with pytest.raises(HTTPException) as error:
            await target.inspect_existing_target(body, connection, credentials)
        assert error.value.detail["code"] == expected
        assert error.value.status_code == status
        assert "not-a-real-secret" not in str(error.value.detail)
        if fault == "slow_namespace":
            assert "timed out" in error.value.detail["message"]
    else:
        observed = await target.inspect_existing_target(body, connection, credentials)
        assert observed["cluster_arn"] == cluster["arn"]
        assert observed["namespace_uid"] == "namespace-uid"
        assert observed["cluster_created_at"] == "2026-01-01T00:00:00+00:00"
    assert calls[:2] == ["sts", "eks"]
    assert ("/api/v1/namespaces/inference" in calls) == (
        fault not in {"wrong_account", "inactive", "bad_ca"}
    )
