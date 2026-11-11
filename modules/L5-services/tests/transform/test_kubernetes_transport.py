"""Installed EKS URLs keep their authority and TLS protections across DNS case."""

import base64
import os
import ssl
from importlib.resources import files
from types import SimpleNamespace

import httpx
import pytest
from botocore.credentials import Credentials

from l5_services.adapters.transform import kubernetes


# Fictional cluster ID using the uppercase hexadecimal endpoint shape returned by EKS.
AWS_ENDPOINT = "https://0123456789ABCDEF0123456789ABCDEF00.gr7.us-east-1.eks.amazonaws.com"
CANONICAL_ENDPOINT = AWS_ENDPOINT.lower()


@pytest.fixture
def transport(monkeypatch):
    requests, settings = [], []
    responses = [httpx.Response(200, json={"kind": "NamespaceList", "items": []})]
    original_client = httpx.Client

    def respond(request):
        requests.append(request)
        return responses.pop(0)

    def client(**kwargs):
        settings.append(kwargs)
        return original_client(**kwargs, transport=httpx.MockTransport(respond))

    def session(**kwargs):
        assert kwargs == {"region_name": "us-east-1"}
        return SimpleNamespace(get_credentials=lambda: Credentials("offline-access", "offline-secret"))

    monkeypatch.setattr(kubernetes.httpx, "Client", client)
    monkeypatch.setattr(kubernetes.boto3, "Session", session)
    certificate = files("l5_services").joinpath("certs/rds-global-bundle.pem").read_bytes()
    return SimpleNamespace(requests=requests, settings=settings, responses=responses,
                           ca=base64.b64encode(certificate).decode())


@pytest.mark.parametrize("endpoint", [
    AWS_ENDPOINT,
    CANONICAL_ENDPOINT,
    AWS_ENDPOINT.upper(),
    AWS_ENDPOINT + "/",
])
def test_eks_hostname_case_preserves_exact_authenticated_destination(endpoint, transport):
    api = kubernetes.TransformKubernetesAPI(endpoint=endpoint, cluster="example", ca=transport.ca, region="us-east-1")
    try:
        assert api.endpoint == CANONICAL_ENDPOINT
        assert api.request("GET", "/api/v1/namespaces") == {"kind": "NamespaceList", "items": []}
        assert len(transport.requests) == 1
        request = transport.requests[0]
        assert str(request.url) == CANONICAL_ENDPOINT + "/api/v1/namespaces"
        assert request.headers["authorization"].startswith("Bearer k8s-aws-v1.")
        settings, = transport.settings
        assert settings["trust_env"] is False and settings["follow_redirects"] is False
        assert settings["verify"].verify_mode == ssl.CERT_REQUIRED
        assert settings["verify"].check_hostname is True
    finally:
        api.client.close()


@pytest.mark.parametrize("endpoint", [
    AWS_ENDPOINT.replace("https:", "http:"),
    AWS_ENDPOINT.removeprefix("https:"),
    "https://eks.amazonaws.com",
    AWS_ENDPOINT + ".example.invalid",
    "https://example.invalid/" + AWS_ENDPOINT,
    "https://[::1]",
    AWS_ENDPOINT + ":443",
    AWS_ENDPOINT + ":",
    AWS_ENDPOINT + ":invalid",
    AWS_ENDPOINT.replace("https://", "https://operator@"),
    AWS_ENDPOINT.replace("https://", "https://operator:password@"),
    AWS_ENDPOINT.replace("https://", "https://@"),
    AWS_ENDPOINT + "@example.invalid",
    AWS_ENDPOINT.replace("https://", "https://example.invalid\\@"),
    AWS_ENDPOINT + "/api/v1/namespaces",
    AWS_ENDPOINT + "//",
    AWS_ENDPOINT + "/%2fexample.invalid",
    AWS_ENDPOINT + "?target=example.invalid",
    AWS_ENDPOINT + "#example.invalid",
])
def test_eks_hostname_case_does_not_relax_url_authority(endpoint, monkeypatch):
    def unexpected_session(**kwargs):
        pytest.fail("Rejected EKS URLs must not initialize AWS credentials or HTTP transport")

    monkeypatch.setattr(kubernetes.boto3, "Session", unexpected_session)
    with pytest.raises(ValueError, match="protected private EKS configuration"):
        kubernetes.TransformKubernetesAPI(endpoint=endpoint, cluster="example", ca="unused", region="us-east-1")


def test_eks_redirect_never_forwards_workload_credentials(transport):
    transport.responses[:] = [httpx.Response(307, headers={"Location": "https://example.invalid/collect"})]
    api = kubernetes.TransformKubernetesAPI(endpoint=AWS_ENDPOINT, cluster="example", ca=transport.ca, region="us-east-1")
    try:
        with pytest.raises(httpx.HTTPStatusError):
            api.request("GET", "/api/v1/namespaces")
        assert len(transport.requests) == 1
        assert str(transport.requests[0].url) == CANONICAL_ENDPOINT + "/api/v1/namespaces"
    finally:
        api.client.close()


@pytest.mark.asyncio
async def test_installed_factory_accepts_aws_hostname_without_rewriting_environment(monkeypatch, transport):
    from l5_services import runtime_support, runtime_transform

    gateway = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: pytest.fail("Factory must not issue requests")))

    async def publish(envelope, delay):
        pytest.fail("Factory must not publish work")

    monkeypatch.setattr(runtime_support, "gateway_transport", lambda: gateway)
    monkeypatch.setattr(runtime_support, "sessions", lambda: object())
    monkeypatch.setattr(runtime_support, "archive_store", lambda service: object())
    monkeypatch.setattr(runtime_support, "queue_publisher", lambda service: publish)
    monkeypatch.setattr(runtime_transform.boto3, "client", lambda *args, **kwargs: object())
    monkeypatch.delenv("L5_TRANSFORM_PROVIDER_ENDPOINT_REF", raising=False)
    for key, value in {
        "AWS_REGION": "us-east-1", "L5_SERVICE_ID": "transform",
        "L5_TRANSFORM_CLUSTER_ENDPOINT": AWS_ENDPOINT,
        "L5_TRANSFORM_CLUSTER_NAME": "example", "L5_TRANSFORM_CLUSTER_CA": transport.ca,
        "L5_TRANSFORM_NODE_NAME": "isolated-example", "L5_TRANSFORM_NODE_UID": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        "L5_TRANSFORM_PROVIDER_NAMESPACE": "transform-provider", "L5_TRANSFORM_CHECK_NAMESPACE": "transform-checks",
        "L5_TRANSFORM_PROVIDER_IMAGE": "example.invalid/provider@sha256:" + "a" * 64,
        "L5_TRANSFORM_CHECK_IMAGE": "example.invalid/check@sha256:" + "b" * 64,
        "L5_TRANSFORM_ARTIFACT_BUCKET": "example-artifacts",
    }.items():
        monkeypatch.setenv(key, value)
    api = None
    try:
        service = runtime_transform.factory()
        api, = service.runtime_connectivity_probe.args
        assert isinstance(api, kubernetes.TransformKubernetesAPI)
        assert service.service_id == "transform" and api.endpoint == CANONICAL_ENDPOINT
        assert os.environ["L5_TRANSFORM_CLUSTER_ENDPOINT"] == AWS_ENDPOINT
        assert transport.requests == []
    finally:
        if api is not None:
            api.client.close()
        await gateway.aclose()
