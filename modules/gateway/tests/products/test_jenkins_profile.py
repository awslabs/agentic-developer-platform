"""Provider Profile selection through the production Go executable and Gateway."""

import asyncio
import hashlib
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import HTTPException, Request
from sqlalchemy import update

from src.internal.auth_deps import verify_internal_or_irsa
from src.product_onboarding import jenkins
from src.products.models import ConnectorModuleAdmission, ProductOperation, ProductSourceBinding
from src.shared.models.vault import UserCredential
from tests.products.test_i01 import HEADERS, REQUEST
from tests.products.test_i08_api import mutation


@pytest.fixture
async def jenkins_source(test_client, db_session, source_member, monkeypatch):
    monkeypatch.setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201, created.text
    root = f"/v1/products/{created.json()['product_id']}/projects/{created.json()['project_id']}"
    credential = UserCredential(
        org_id=source_member.org_id,
        user_id=source_member.user_id,
        service="jenkins",
        credential_type="basic_auth",
        label="Controlled Jenkins",
        secret_arn="fixture-only",
    )
    db_session.add_all([credential, ConnectorModuleAdmission(tenant_id=source_member.org_id, enabled=True)])
    await db_session.commit()
    state = {"reads": [], "version": "fixture-version", "provider_failure": False, "revoke": False}
    payload = json.dumps({"url": "https://jenkins.example.test/jenkins", "username": "fixture-reader", "token": "fixture-only"})
    secrets = Mock(
        current_version_id=Mock(side_effect=lambda _: state["version"]),
        get_secret_at_version=Mock(side_effect=lambda _, version: (payload, version)),
    )
    monkeypatch.setattr("src.auth.vault_routes.get_secrets_manager", lambda: secrets)

    def provider(request):
        state["reads"].append(request)
        assert request.method == "GET" and request.url.host == "jenkins.example.test"
        path = request.url.raw_path.split(b"?", 1)[0]
        assert request.headers["authorization"].startswith("Basic ")
        assert path == b"/jenkins/job/team%20space/job/api/api/json"
        assert request.url.params["tree"] == "fullName,name,_class"
        if state["provider_failure"]:
            return httpx.Response(503, text="fixture unavailable")
        if state.get("wrong_job"):
            return httpx.Response(
                200, json={"_class": "hudson.model.FreeStyleProject", "name": "private-sibling", "fullName": "team space/private-sibling"}
            )
        return httpx.Response(
            200,
            json={
                "_class": "hudson.model.FreeStyleProject",
                "name": "api",
                "fullName": "team space/api",
                "unrequested": "private-sibling",
            },
        )

    # Inject only the native HTTP transport; preserve bounded reads, secret
    # version checks, Gateway routes and production Go provider execution.
    monkeypatch.setattr(
        jenkins,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(provider), **kwargs),
            BasicAuth=httpx.BasicAuth,
        ),
    )
    selection = {
        "kind": "ci_job",
        "provider": "jenkins",
        "namespace": "team space",
        "native_id": "team space/api",
        "connection_ref": {"kind": "credential", "id": credential.id},
    }
    linked = await test_client.post(root + "/bindings", json=selection, headers=mutation(1, "jenkins_binding_123456"))
    assert linked.status_code == 201, linked.text
    assert linked.json()["status"] == "unverified"
    binding_id = linked.json()["id"]
    verified = await test_client.post(root + f"/bindings/{binding_id}/verify", headers=mutation(2, "jenkins_verify_123456"))
    assert verified.status_code == 202 and verified.json()["status"] == "succeeded", verified.text
    listed = await test_client.get(root + "/sources")
    selected = next(source for source in listed.json()["items"] if source["provider"] == "jenkins")
    assert selected["connection_ref"] == selection["connection_ref"] and selected["capabilities"] == ["ci_job"]
    started = await test_client.post(root + "/onboarding-sessions", json={}, headers=mutation(2, "jenkins_session_123456"))
    assert started.status_code == 201, started.text
    return {"root": root, "binding_id": binding_id, "session_id": started.json()["id"], "state": state, "credential": credential, "secrets": secrets}


@pytest.fixture
def go_profile_source(jenkins_source):
    return jenkins_source


@pytest.fixture
async def go_profile_process(test_client, db_session, app, source_member, go_profile_source, monkeypatch, tmp_path):
    executable = os.getenv("DEVLAKE_CONNECTOR_BINARY")
    if not executable:
        pytest.skip("set DEVLAKE_PROFILE_PYTEST when running scripts/test-providers.sh for the real Go process proof")
    loop = asyncio.get_running_loop()
    state = go_profile_source["state"]
    state["callbacks"] = []
    service = source_member.model_copy(
        update={
            "user_id": "iam-agent:registered-connector-api",
            "agent_registry_id": "registered-connector-api",
            "account_type": "service",
            "auth_source": "iam",
            "scope": "internal",
            "credential_scopes": ["connector:profile:read"],
        }
    )

    async def verified(request: Request):
        request.state.token_context = service

    app.dependency_overrides[verify_internal_or_irsa] = verified

    async def gateway(path, body):
        if path.endswith("/jenkins-page") and state["revoke"]:
            await db_session.execute(
                update(ProductSourceBinding)
                .where(
                    ProductSourceBinding.tenant_id == source_member.org_id,
                    ProductSourceBinding.id == go_profile_source["binding_id"],
                )
                .values(status="revoked")
            )
            await db_session.commit()
        return await test_client.post(path, json=body)

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, body):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 - stdlib HTTP handler interface
            assert self.path == "/credentials"
            self.reply(
                200,
                json.dumps(
                    {
                        "AccessKeyId": "fixture-access",
                        "SecretAccessKey": "fixture-secret",
                        "Token": "fixture-session",
                        "Expiration": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                    }
                ).encode(),
            )

        def do_POST(self):  # noqa: N802 - stdlib HTTP handler interface
            assert self.headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=fixture-access/")
            assert self.headers["X-Amz-Security-Token"] == "fixture-session"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            fields = {"tenant_id", "product_id", "project_id", "operation_id", "attempt_id", "binding_id", "cursor", "limit"}
            if self.path.endswith("/provider-page"):
                fields |= {"method", "path", "query"}
            assert set(body) == fields
            state["callbacks"].append(self.path)
            result = asyncio.run_coroutine_threadsafe(gateway(self.path, body), loop).result(timeout=15)
            assert "private-sibling" not in result.text
            self.reply(result.status_code, result.content)

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(minutes=1))
        .not_valid_after(datetime.now(UTC) + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    server = ThreadingHTTPServer(("127.0.0.1", 0), Callback)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert_path, key_path)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    callback = f"https://127.0.0.1:{server.server_port}"
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(("AWS_", "CONNECTOR_", "FEATURE_DEVLAKE_")) and key != "SSL_CERT_FILE"
    }
    environment.update(
        {
            "FEATURE_DEVLAKE_CONNECTORS_ENABLED": "true",
            "CONNECTOR_API_LISTEN": f"127.0.0.1:{port}",
            "CONNECTOR_GATEWAY_URL": callback,
            "AWS_REGION": "us-east-1",
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_CONTAINER_CREDENTIALS_FULL_URI": callback + "/credentials",
            "SSL_CERT_FILE": str(cert_path),
        }
    )
    process = subprocess.Popen([executable], env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    address = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(
        "src.product_onboarding.discovery.configured_devlake", lambda: (address + "/v1/profile-discovery", "registered-connector-api")
    )
    try:
        async with httpx.AsyncClient(timeout=1) as client:
            for _ in range(100):
                try:
                    assert (await client.get(address + "/healthz")).status_code == 200
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
            else:
                pytest.fail("Go connector did not start")
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
        await asyncio.to_thread(process.wait, timeout=10)
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        thread.join(timeout=5)


async def discover(client, source, key, revision=2):
    response = await client.post(
        source["root"] + f"/onboarding-sessions/{source['session_id']}/discoveries",
        json={"binding_ids": [source["binding_id"]], "adapter": "devlake"},
        headers=mutation(revision, key),
    )
    assert response.status_code == 202, response.text
    return response.json()


@pytest.mark.asyncio
async def test_jenkins_real_go_profile_selection_readback_and_go_loss(test_client, jenkins_source, go_profile_process, tmp_path, monkeypatch):
    source = jenkins_source
    discovery = await discover(test_client, source, "jenkins_discovery_123456")
    assert discovery["coverage"] == "complete", discovery
    assert len(discovery["resources"]) == 1
    item = discovery["resources"][0]
    assert (item["kind"], item["namespace"], item["native_id"], item["full_name"]) == ("ci_job", "team space", "team space/api", "team space/api")
    assert item["provenance"] == "observation_only"
    execution_url = source["root"] + f"/operations/{discovery['id']}/execution"
    execution = await test_client.get(execution_url)
    assert execution.status_code == 200, execution.text
    assert execution.headers["cache-control"] == "no-store"
    proof = execution.json()["pages"][0]
    assert {key: value for key, value in proof["page"]["items"][0].items() if key != "observed_at"} == {
        key: value for key, value in item.items() if key not in ("binding_id", "observed_at")
    }
    assert proof["runtime"]["provider_function"].endswith("jenkins/api.ADPListRemoteScopes")
    assert proof["runtime"]["executable_sha256"] == hashlib.sha256(Path(os.environ["DEVLAKE_CONNECTOR_BINARY"]).read_bytes()).hexdigest()
    assert proof["broker"]["action"] == "jenkins.job.read"
    assert proof["broker"]["work"]["attempt_id"] == proof["runtime"]["request"]["attempt_id"]
    assert not any(value in execution.text for value in ("fixture-secret", "fixture-only", "jenkins.example.test", "private-sibling"))
    foreign_attempt = await test_client.get(execution_url, params={"attempt_id": "foreign-attempt"})
    assert foreign_attempt.status_code == 404
    root = Path(__file__).resolve().parents[4]
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.syspath_prepend(str(root / "modules/insights/poc/devlake"))
    from modules.insights.tests.devlake_poc.execution_fixture import exercise_consumers

    bindings = (await test_client.get(source["root"] + "/bindings?limit=100")).json()
    operation = (await test_client.get(source["root"] + f"/operations/{discovery['id']}")).json()
    exercise_consumers(
        execution.json(), operation, bindings, tmp_path, Path(os.environ["DEVLAKE_CONNECTOR_BINARY"]), Path(os.environ["DEVLAKE_CONNECTOR_ASSETS"])
    )
    applied = await test_client.post(
        source["root"] + f"/onboarding-sessions/{source['session_id']}/source-enrichment",
        json={"operation_id": discovery["id"]},
        headers=mutation(2, "jenkins_apply_123456"),
    )
    assert applied.status_code == 200 and applied.json()["revision"] == 3, applied.text
    readback = await test_client.get(source["root"])
    assert readback.status_code == 200, readback.text
    reference = readback.json()["configuration"]["advanced"]["pipelines"][0]
    assert reference["record_type"] == "ci_job" and reference["record_id"] == "team space/api"
    assert reference["record_revision"] == item["source_revision"]
    assert len(source["state"]["reads"]) == 2
    assert source["state"]["callbacks"] == ["/internal/v1/profile-discovery/resolve", "/internal/v1/profile-discovery/jenkins-page"]
    go_profile_process.terminate()
    await asyncio.to_thread(go_profile_process.wait, timeout=10)
    failed = await discover(test_client, source, "jenkins_stopped_123456", revision=3)
    assert failed["coverage"] == "unavailable" and not failed.get("resources")
    assert len(source["state"]["reads"]) == 2  # no native fallback
    assert (await test_client.get(source["root"] + f"/operations/{failed['id']}/execution")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["revoke", "provider_failure", "wrong_job"])
async def test_jenkins_real_go_rejects_revoked_work_and_provider_failure(test_client, jenkins_source, go_profile_process, failure):
    source = jenkins_source
    source["state"][failure] = True
    result = await discover(test_client, source, "jenkins_denied_123456")
    assert result["coverage"] in ("unavailable", "denied") and not result.get("resources")
    assert len(source["state"]["reads"]) == (1 if failure == "revoke" else 2)
    readback = await test_client.get(source["root"])
    assert not (readback.json()["configuration"].get("advanced") or {}).get("pipelines")


@pytest.mark.asyncio
async def test_jenkins_flag_off_and_secret_rotation_fail_before_provider(test_client, jenkins_source, monkeypatch):
    source = jenkins_source
    state = source["state"]
    credential = source["credential"]
    state["version"] = "rotated-version"
    secrets = Mock(current_version_id=Mock(return_value=state["version"]))
    with pytest.raises(HTTPException) as failure:
        await jenkins.read_jenkins(credential, secrets, name="team space/api", expected_version="fixture-version")
    assert failure.value.status_code == 409
    secrets.get_secret_at_version.assert_not_called()
    assert len(state["reads"]) == 1
    monkeypatch.setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "false")
    sources = await test_client.get(source["root"] + "/sources")
    assert all(item["provider"] != "jenkins" for item in sources.json()["items"])
    bindings = await test_client.get(source["root"] + "/bindings")
    assert bindings.json()["items"][0]["status"] == "restricted"
    assert len(state["reads"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["revoked", "expired", "disabled", "consumer"])
async def test_jenkins_execution_readback_requires_current_authority(
    test_client, jenkins_source, go_profile_process, db_session, source_member, monkeypatch, changed
):
    discovery = await discover(test_client, jenkins_source, "jenkins_evidence_auth_123456")
    url = jenkins_source["root"] + f"/operations/{discovery['id']}/execution"
    assert (await test_client.get(url)).status_code == 200
    operation = await db_session.get(ProductOperation, (source_member.org_id, discovery["id"]))
    if changed == "revoked":
        binding = await db_session.get(ProductSourceBinding, (source_member.org_id, jenkins_source["binding_id"]))
        binding.status = "revoked"
    elif changed == "expired":
        operation.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    elif changed == "consumer":
        operation.request = {**operation.request, "consumer": "other-consumer"}
    else:
        monkeypatch.setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "false")
    await db_session.commit()
    refused = await test_client.get(url)
    assert refused.status_code == 404 and "pages" not in refused.text


@pytest.mark.asyncio
async def test_jenkins_execution_limit_preserves_discovery_without_partial_proof(
    test_client, jenkins_source, go_profile_process, db_session, source_member, monkeypatch
):
    monkeypatch.setattr("src.product_onboarding.discovery_evidence.MAX_BYTES", 1)
    discovery = await discover(test_client, jenkins_source, "jenkins_evidence_limit_123456")
    assert discovery["coverage"] == "complete" and len(discovery["resources"]) == 1
    operation = await db_session.get(ProductOperation, (source_member.org_id, discovery["id"]))
    assert operation.receipt["execution_status"] == "limit_exceeded" and operation.receipt["execution_pages"] == []
    response = await test_client.get(jenkins_source["root"] + f"/operations/{discovery['id']}/execution")
    assert response.status_code == 404 and "pages" not in response.text


@pytest.mark.asyncio
async def test_unbound_jenkins_picker_uses_authorized_credential_and_refuses_disabled_context(
    test_client, db_session, jenkins_source, monkeypatch, app
):
    from src.product_onboarding import source_discovery
    from src.products import source_routes

    root = jenkins_source["root"]
    binding_id = jenkins_source["binding_id"]
    credential = jenkins_source["credential"]
    app.dependency_overrides[source_routes.get_secrets_manager] = lambda: jenkins_source["secrets"]
    current = await test_client.get(root)
    assert current.status_code == 200
    unlinked = await test_client.delete(root + "/bindings/" + binding_id, headers=mutation(current.json()["revision"], "picker_unlink_123456"))
    assert unlinked.status_code == 200, unlinked.text
    calls = []

    def provider(request):
        calls.append(request)
        assert request.method == "GET" and request.url.path == "/jenkins/api/json"
        assert request.headers["Authorization"].startswith("Basic ")
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "name": "platform",
                        "fullName": "platform",
                        "_class": "com.cloudbees.hudson.plugins.folder.Folder",
                        "jobs": [{"name": "build", "fullName": "platform/build", "_class": "hudson.model.FreeStyleProject"}],
                    }
                ]
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(source_discovery.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(provider), **kwargs))
    selector = root + "/sources?connection_kind=credential&connection_id=" + credential.id
    result = await test_client.get(selector)
    assert result.status_code == 200, result.text
    assert result.json()["items"][0]["coverage"] == "complete"
    assert result.json()["items"][0]["resources"][0]["native_id"] == "platform/build"
    assert len(calls) == 1
    exact_bound = await test_client.get(selector + "&limit=1")
    assert exact_bound.status_code == 200
    assert exact_bound.json()["items"][0]["coverage"] == "complete"
    assert exact_bound.json()["items"][0]["resources"][0]["native_id"] == "platform/build"
    assert len(calls) == 2
    from src.products.models import ConnectorModuleAdmission

    admission = await db_session.get(ConnectorModuleAdmission, credential.org_id)
    admission.enabled = False
    await db_session.commit()
    refused = await test_client.get(selector)
    assert refused.status_code == 404 and len(calls) == 2


@pytest.mark.asyncio
async def test_unbound_argocd_picker_uses_authorized_credential_and_refuses_disabled_context(
    test_client, db_session, jenkins_source, monkeypatch, app
):
    from src.product_onboarding import expanded_provider
    from src.products import source_routes

    credential = UserCredential(
        org_id=jenkins_source["credential"].org_id,
        user_id=jenkins_source["credential"].user_id,
        service="argocd",
        credential_type="bearer",
        label="Controlled Argo CD",
        secret_arn="argocd-fixture-only",
    )
    db_session.add(credential)
    await db_session.commit()
    secret = json.dumps({"url": "https://argo.example.test", "token": "fixture-only"})
    secrets = Mock(current_version_id=Mock(return_value="fixture-version"), get_secret_at_version=Mock(return_value=(secret, "fixture-version")))
    app.dependency_overrides[source_routes.get_secrets_manager] = lambda: secrets
    calls = []
    served = {"complete": True}

    def provider(request):
        calls.append(request)
        assert request.method == "GET" and str(request.url) == "https://argo.example.test/api/v1/applications"
        assert request.headers["Authorization"] == "Bearer fixture-only"
        payload = {"items": [{"metadata": {"name": "release", "namespace": "default"}, "spec": {"project": "platform"}}]}
        if served["complete"]:
            payload["metadata"] = {"remainingItemCount": 0}
        return httpx.Response(200, json=payload)

    client = httpx.AsyncClient
    monkeypatch.setattr(expanded_provider.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(provider), **kwargs))
    selector = jenkins_source["root"] + "/sources?connection_kind=credential&connection_id=" + credential.id
    result = await test_client.get(selector)
    assert result.status_code == 200, result.text
    assert result.json()["items"][0]["coverage"] == "complete"
    assert result.json()["items"][0]["resources"][0]["namespace"] == "platform/default"
    assert len(calls) == 1
    assert secrets.current_version_id.call_count == 2
    exact_bound = await test_client.get(selector + "&limit=1")
    assert exact_bound.status_code == 200
    assert exact_bound.json()["items"][0]["coverage"] == "complete"
    assert exact_bound.json()["items"][0]["resources"][0]["native_id"] == "release"
    assert len(calls) == 2
    served["complete"] = False
    incomplete = await test_client.get(selector)
    assert incomplete.status_code == 200
    assert incomplete.json()["items"][0]["coverage"] == "unavailable"
    assert incomplete.json()["items"][0].get("resources") in (None, [])
    served["complete"] = True
    admission = await db_session.get(ConnectorModuleAdmission, credential.org_id)
    admission.enabled = False
    await db_session.commit()
    refused = await test_client.get(selector)
    assert refused.status_code == 404 and len(calls) == 3
    assert secrets.current_version_id.call_count == 6


@pytest.mark.asyncio
async def test_argocd_picker_to_real_go_discovery_and_saved_profile(
    test_client,
    db_session,
    app,
    source_member,
    jenkins_source,
    go_profile_process,
    monkeypatch,
):
    from src.product_onboarding import expanded_provider
    from src.products import source_routes

    source = jenkins_source
    credential = UserCredential(
        org_id=source_member.org_id,
        user_id=source_member.user_id,
        service="argocd",
        credential_type="bearer",
        label="Argo CD",
        secret_arn="argo-fixture",
    )
    db_session.add(credential)
    await db_session.commit()
    material = json.dumps({"url": "https://argo.example.test", "token": "fixture-only"})
    secrets = Mock(current_version_id=Mock(return_value="v1"), get_secret_at_version=Mock(return_value=(material, "v1")))
    app.dependency_overrides[source_routes.get_secrets_manager] = lambda: secrets
    monkeypatch.setattr("src.auth.vault_routes.get_secrets_manager", lambda: secrets)
    application = {"metadata": {"name": "checkout", "namespace": "workloads"}, "spec": {"project": "team"}}
    reads = []

    def native(request):
        reads.append(request)
        assert request.headers["Authorization"] == "Bearer fixture-only"
        if request.url.path == "/api/v1/applications":
            return httpx.Response(200, json={"metadata": {}, "items": [application]})
        assert request.url.path == "/api/v1/applications/checkout"
        assert dict(request.url.params) == {"project": "team", "appNamespace": "workloads"}
        return httpx.Response(200, json=application)

    monkeypatch.setattr(
        expanded_provider,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(native), **kw),
            HTTPError=httpx.HTTPError,
        ),
    )
    listed = await test_client.get(
        source["root"] + "/sources",
        params={
            "connection_kind": "credential",
            "connection_id": credential.id,
        },
    )
    assert listed.status_code == 200, listed.text
    candidate = listed.json()["items"][0]["resources"][0]
    assert (candidate["kind"], candidate["namespace"], candidate["native_id"]) == (
        "deployment_application",
        "team/workloads",
        "checkout",
    )
    linked = await test_client.post(
        source["root"] + "/bindings",
        json={
            **{key: candidate[key] for key in ("kind", "namespace", "native_id")},
            "provider": "argocd",
            "connection_ref": {"kind": "credential", "id": credential.id},
        },
        headers=mutation(2, "argocd_selected_bind_123456"),
    )
    assert linked.status_code == 201, linked.text
    binding_id = linked.json()["id"]
    verified = await test_client.post(source["root"] + f"/bindings/{binding_id}/verify", headers=mutation(3, "argocd_selected_verify_123456"))
    assert verified.status_code == 202 and verified.json()["status"] == "succeeded", verified.text
    result = await discover(test_client, {**source, "binding_id": binding_id}, "argocd_selected_discover_123456", revision=3)
    assert result["coverage"] == "complete" and len(result["resources"]) == 1, result
    assert result["resources"][0]["source_revision"] == candidate["source_revision"]
    execution = await test_client.get(source["root"] + f"/operations/{result['id']}/execution")
    assert execution.status_code == 200, execution.text
    runtime = execution.json()["pages"][0]["runtime"]
    assert runtime["provider_function"] == "github.com/apache/devlake/plugins/argocd/api.ADPListRemoteScopes"
    assert runtime["executable_sha256"] == hashlib.sha256(Path(os.environ["DEVLAKE_CONNECTOR_BINARY"]).read_bytes()).hexdigest()
    applied = await test_client.post(
        source["root"] + f"/onboarding-sessions/{source['session_id']}/source-enrichment",
        json={"operation_id": result["id"]},
        headers=mutation(3, "argocd_selected_save_123456"),
    )
    assert applied.status_code == 200, applied.text
    saved = await test_client.get(source["root"])
    reference = saved.json()["configuration"]["advanced"]["deployments"][0]
    assert reference["record_id"] == "checkout" and reference["record_type"] == "deployment_application"
    assert reference["source_connection_id"] == credential.id and reference["record_revision"] == candidate["source_revision"]
    assert len(reads) == 3  # Picker, verification, then the Go-dispatched provider read.
    assert source["state"]["callbacks"] == [
        "/internal/v1/profile-discovery/resolve",
        "/internal/v1/profile-discovery/provider-page",
        "/internal/v1/profile-discovery/resolve",
    ]
    assert not any(value in execution.text for value in ("fixture-only", "fixture-secret", "argo.example.test"))


@pytest.fixture
async def sonar_source(test_client, db_session, source_member, jenkins_source, app, monkeypatch):
    from src.product_onboarding import expanded_provider
    from src.products import source_routes

    credential = UserCredential(
        org_id=source_member.org_id,
        user_id=source_member.user_id,
        service="sonarqube",
        credential_type="api_key",
        label="Controlled SonarQube",
        secret_arn="sonar-fixture-only",
    )
    db_session.add(credential)
    await db_session.commit()
    material = json.dumps({"url": "https://sonar.example.test", "token": "fixture-sonar-token"})
    state = {"version": "v1", "failure": None, "reads": []}
    secrets = Mock(
        current_version_id=Mock(side_effect=lambda _: state["version"]),
        get_secret_at_version=Mock(return_value=(material, "v1")),
    )
    app.dependency_overrides[source_routes.get_secrets_manager] = lambda: secrets
    monkeypatch.setattr("src.auth.vault_routes.get_secrets_manager", lambda: secrets)
    component = {"key": "team:api", "name": "API quality"}

    def native(request):
        state["reads"].append(request.url.path)
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer fixture-sonar-token"
        if request.url.path == "/api/components/show":
            assert dict(request.url.params) == {"component": "team:api"}
            return httpx.Response(200, json={"component": component})
        assert request.url.path == "/api/components/search_projects"
        assert dict(request.url.params) == {"p": "1", "ps": "100"}
        payload = {"paging": {"pageIndex": 1, "pageSize": 100, "total": 1}, "components": [component]}
        if state["failure"] == "partial":
            payload["paging"]["total"] = 101
        elif state["failure"] == "boolean_total":
            payload["paging"]["total"] = True
        elif state["failure"] == "duplicate":
            payload["components"] = [component, component]
            payload["paging"]["total"] = 2
        elif state["failure"] == "rotation":
            state["version"] = "v2"
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(
        expanded_provider,
        "httpx",
        SimpleNamespace(AsyncClient=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(native), **kw), HTTPError=httpx.HTTPError),
    )
    selector = jenkins_source["root"] + "/sources?connection_kind=credential&connection_id=" + credential.id + "&limit=100"
    return {**jenkins_source, "credential": credential, "selector": selector, "sonar_state": state}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["partial", "boolean_total", "duplicate", "rotation"])
async def test_sonarqube_picker_does_not_publish_incomplete_or_stale_projects(test_client, sonar_source, failure):
    sonar_source["sonar_state"]["failure"] = failure
    result = await test_client.get(sonar_source["selector"])
    assert result.status_code == 200, result.text
    assert result.json()["items"][0]["coverage"] == "unavailable"
    assert result.json()["items"][0].get("resources") in (None, [])
    assert sonar_source["sonar_state"]["reads"] == ["/api/components/search_projects"]


@pytest.mark.asyncio
async def test_sonarqube_picker_to_real_go_profile_preserves_authority(test_client, db_session, sonar_source, go_profile_process, monkeypatch):
    from src.product_onboarding.discovery_evidence import capture_page

    source = sonar_source
    listed = await test_client.get(source["selector"])
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["coverage"] == "complete"
    candidate = listed.json()["items"][0]["resources"][0]
    assert tuple(candidate[k] for k in ("kind", "namespace", "native_id", "name")) == ("quality_project", "/", "team:api", "API quality")
    expected_revision = "observation-sha256:" + hashlib.sha256(b"quality_project\0/\0team:api\0API quality").hexdigest()
    assert candidate["source_revision"] == expected_revision
    linked = await test_client.post(
        source["root"] + "/bindings",
        json={
            "provider": "sonarqube",
            "kind": "quality_project",
            "namespace": "/",
            "native_id": "team:api",
            "connection_ref": {"kind": "credential", "id": source["credential"].id},
        },
        headers=mutation(2, "sonar_selected_bind_123456"),
    )
    assert linked.status_code == 201, linked.text
    binding_id = linked.json()["id"]
    verified = await test_client.post(source["root"] + f"/bindings/{binding_id}/verify", headers=mutation(3, "sonar_selected_verify_123456"))
    assert verified.status_code == 202 and verified.json()["status"] == "succeeded", verified.text
    result = await discover(test_client, {**source, "binding_id": binding_id}, "sonar_selected_discover_123456", revision=3)
    assert result["coverage"] == "complete" and len(result["resources"]) == 1, result
    assert result["resources"][0]["source_revision"] == expected_revision
    execution_url = source["root"] + f"/operations/{result['id']}/execution"
    execution = await test_client.get(execution_url)
    assert execution.status_code == 200, execution.text
    proof = execution.json()["pages"][0]
    assert proof["runtime"]["provider_function"] == "github.com/apache/devlake/plugins/sonarqube/api.ADPListRemoteScopes"
    assert proof["runtime"]["executable_sha256"] == hashlib.sha256(Path(os.environ["DEVLAKE_CONNECTOR_BINARY"]).read_bytes()).hexdigest()
    assert proof["broker"]["action"] == "sonarqube.project.read"
    assert proof["page"]["items"][0]["namespace"] == ""  # Preserve the actual Go response.
    tampered = {**proof["page"], "execution": proof["runtime"]}
    tampered["items"] = [{**proof["page"]["items"][0], "source_revision": "observation-sha256:" + "0" * 64}]
    assert capture_page(proof["runtime"]["request"], tampered) is None
    assert not any(value in execution.text for value in ("fixture-sonar-token", "sonar.example.test", "fixture-only"))
    before = (await test_client.get(source["root"])).json()
    applied = await test_client.post(
        source["root"] + f"/onboarding-sessions/{source['session_id']}/source-enrichment",
        json={"operation_id": result["id"]},
        headers=mutation(3, "sonar_selected_save_123456"),
    )
    assert applied.status_code == 200, applied.text
    saved = (await test_client.get(source["root"])).json()
    reference = saved["configuration"]["advanced"]["observability"][0]
    assert reference["record_type"] == "quality_project" and reference["record_id"] == "team:api"
    assert reference["record_revision"] == expected_revision and reference["source_connection_id"] == source["credential"].id
    assert saved["configuration"].get("basic") == before["configuration"].get("basic")
    assert source["sonar_state"]["reads"] == ["/api/components/search_projects", "/api/components/show", "/api/components/search_projects"]
    await db_session.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == binding_id).values(status="revoked"))
    await db_session.commit()
    assert (await test_client.get(execution_url)).status_code == 404
    denied = await test_client.post(
        source["root"] + f"/onboarding-sessions/{source['session_id']}/discoveries",
        json={"binding_ids": [binding_id], "adapter": "devlake"},
        headers=mutation(4, "sonar_revoked_discover_123456"),
    )
    assert denied.status_code == 404 and denied.json()["detail"]["code"] == "not_found"
    monkeypatch.setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "false")
    assert (await test_client.get(source["selector"])).status_code == 404
    assert len(source["sonar_state"]["reads"]) == 3
