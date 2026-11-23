"""Synthetic certificate and fake-provider checks for strict CA export."""

import hashlib
import importlib.util
import http.server
import json
import ssl
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


spec = importlib.util.spec_from_file_location("export_runner_ca", Path(__file__).parents[1] / "export-runner-ca.py")
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)
ARN = "arn:aws:acm:us-east-1:123456789012:certificate/00000000-0000-4000-8000-000000000001"
URL = "https://gitlab.example.test/gitlab"


def certificates(*, hostname="gitlab.example.test", expired=False, include_private_key=False):
    root_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic approved root")])
    root = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(root_key.public_key())
            .serial_number(100).not_valid_before(datetime(2020, 1, 1, tzinfo=UTC))
            .not_valid_after(datetime(2090, 1, 1, tzinfo=UTC))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(root_key, hashes.SHA256()))
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)]))
            .issuer_name(name).public_key(leaf_key.public_key()).serial_number(101)
            .not_valid_before(datetime(2010, 1, 1, tzinfo=UTC))
            .not_valid_after(datetime(2020 if expired else 2090, 1, 1, tzinfo=UTC))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(root_key, hashes.SHA256()))
    result = (leaf.public_bytes(serialization.Encoding.PEM).decode(),
              root.public_bytes(serialization.Encoding.PEM).decode())
    if include_private_key:
        return (*result, leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                serialization.NoEncryption()))
    return result


def fixture(tmp_path, *, hostname="gitlab.example.test", expired=False, chain=True, response=None):
    leaf, root = certificates(hostname=hostname, expired=expired)
    root_path = tmp_path / "approved-root.pem"
    root_path.write_text(root)
    acm = SimpleNamespace(get_certificate=lambda **kwargs: {
        "Certificate": leaf, "CertificateChain": root if chain else None,
    })
    secrets = FakeCaSecrets()
    seen = []

    def request(query):
        seen.append(query.url)
        assert "PRIVATE-TOKEN" not in query.headers and "Authorization" not in query.headers
        if query.url.path.endswith("/api/v4/version"):
            return httpx.Response(401, json={"message": "401 Unauthorized"})
        assert query.url.path == "/gitlab/-/liveness"
        return response or httpx.Response(200, json={"status": "ok"})

    transport = httpx.MockTransport(request)
    return acm, secrets, root_path, hashlib.sha256(root.encode()).hexdigest(), transport, seen


class FakeCaSecrets:
    def __init__(self):
        self.value = None
        self.puts = 0

    def put_secret_value(self, **kwargs):
        assert kwargs["SecretId"] == "adp/dev/gitlab/ca-chain"
        self.value = kwargs["SecretString"]
        self.puts += 1
        return {"VersionId": "synthetic-version-id"}

    def get_secret_value(self, **kwargs):
        assert kwargs["SecretId"] == "adp/dev/gitlab/ca-chain"
        assert kwargs["VersionId"] == "synthetic-version-id"
        return {"SecretString": self.value}


def export(acm, secrets, root_path, fingerprint, transport):
    return exporter.export_ca(acm, secrets, "dev", ARN, URL, str(root_path), fingerprint, transport=transport)


OPERATION = '11111111-2222-4333-8444-555555555555'


class OperationSecrets:
    def __init__(self, *, value=None, stages=None, lost_response=False, no_write=False):
        self.value, self.calls = value, []
        self.stages = ['AWSCURRENT'] if stages is None else stages
        self.lost_response, self.no_write = lost_response, no_write

    def get_secret_value(self, **kwargs):
        from botocore.exceptions import ClientError
        self.calls.append(('read', kwargs))
        assert kwargs == {'SecretId': 'adp/dev/gitlab/ca-chain', 'VersionId': OPERATION}
        if self.value is None:
            raise ClientError({'Error': {'Code': 'ResourceNotFoundException', 'Message': 'private-body'}}, 'GetSecretValue')
        return {'SecretString': self.value, 'VersionId': OPERATION, 'VersionStages': self.stages}

    def put_secret_value(self, **kwargs):
        self.calls.append(('write', kwargs))
        assert kwargs['ClientRequestToken'] == OPERATION
        if not self.no_write:
            self.value = kwargs['SecretString']
        if self.lost_response:
            raise TimeoutError('private-response')
        return {'VersionId': OPERATION}


@pytest.mark.parametrize('lost_response', [False, True])
def test_operation_write_reconciles_exact_version_and_is_idempotent(tmp_path, lost_response):
    acm, _, root, fingerprint, transport, _ = fixture(tmp_path)
    secrets = OperationSecrets(lost_response=lost_response)
    for _ in range(2):
        assert exporter.export_ca(acm, secrets, 'dev', ARN, URL, str(root), fingerprint,
                                  transport=transport, client_request_token=OPERATION) == {
                                      'status': 'exported', 'version_id': OPERATION}
    assert [operation for operation, _ in secrets.calls] == ['read', 'write', 'read', 'read']


@pytest.mark.parametrize('failure', ['different_chain', 'not_current', 'ambiguous_missing', 'initial_read_denied'])
def test_operation_conflicts_and_unresolved_writes_never_retry_write(tmp_path, failure):
    acm, _, root, fingerprint, transport, _ = fixture(tmp_path)
    secrets = OperationSecrets(value='other' if failure == 'different_chain' else root.read_text()
                               if failure == 'not_current' else None,
                               stages=[] if failure == 'not_current' else None,
                               lost_response=failure == 'ambiguous_missing', no_write=failure == 'ambiguous_missing')
    if failure == 'initial_read_denied':
        def denied(**kwargs):
            raise RuntimeError('private-denial-body')
        secrets.get_secret_value = denied
    with pytest.raises(exporter.CaExportError) as error:
        exporter.export_ca(acm, secrets, 'dev', ARN, URL, str(root), fingerprint,
                           transport=transport, client_request_token=OPERATION)
    assert 'private-' not in str(error.value)
    assert sum(operation == 'write' for operation, _ in secrets.calls) == (failure == 'ambiguous_missing')


@pytest.mark.parametrize('token', ['arbitrary', '', True, '0' * 36])
def test_operation_requires_fixed_uuid_before_provider_access(tmp_path, token):
    acm, secrets, root, fingerprint, transport, seen = fixture(tmp_path)
    with pytest.raises(exporter.CaExportError, match='invalid_ca_operation_id'):
        exporter.export_ca(acm, secrets, 'dev', ARN, URL, str(root), fingerprint,
                           transport=transport, client_request_token=token)
    assert secrets.puts == 0 and not seen


def test_valid_certificate_exports_only_approved_ca_and_probes_private_route(tmp_path):
    acm, secrets, root_path, fingerprint, transport, seen = fixture(tmp_path)
    assert export(acm, secrets, root_path, fingerprint, transport) == {
        "status": "exported", "version_id": "synthetic-version-id",
    }
    assert secrets.puts == 1
    assert secrets.value == root_path.read_text()
    assert seen == [URL + "/-/liveness"]


@pytest.mark.parametrize("failure", ["wrong_host", "expired", "missing_chain", "unapproved_root", "bad_fingerprint"])
def test_wrong_or_incomplete_trust_refuses_before_storage(tmp_path, failure):
    acm, secrets, root_path, fingerprint, transport, seen = fixture(
        tmp_path, hostname="other.example.test" if failure == "wrong_host" else "gitlab.example.test",
        expired=failure == "expired", chain=failure != "missing_chain",
    )
    if failure == "unapproved_root":
        _, unrelated_root = certificates()
        root_path.write_text(unrelated_root)
        fingerprint = hashlib.sha256(unrelated_root.encode()).hexdigest()
    if failure == "bad_fingerprint":
        fingerprint = "0" * 64
    with pytest.raises(exporter.CaExportError):
        export(acm, secrets, root_path, fingerprint, transport)
    assert secrets.puts == 0
    assert seen == []


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"Location": "https://public.example.test/gitlab"}),
    httpx.Response(401, json={"message": "401 Unauthorized"}),
    httpx.Response(403, text="Forbidden"),
    httpx.Response(503, json={"status": "failed"}),
    httpx.Response(500, text="synthetic-private-provider-payload"),
    httpx.Response(200, text="synthetic-private-provider-payload"),
    httpx.Response(200, json={"version": "synthetic-version"}),
    httpx.Response(200, json={"status": "failed"}),
    httpx.Response(200, json=[{"status": "ok"}]),
])
def test_redirect_or_invalid_private_route_never_exports(tmp_path, response):
    acm, secrets, root_path, fingerprint, transport, seen = fixture(tmp_path, response=response)
    with pytest.raises(exporter.CaExportError) as error:
        export(acm, secrets, root_path, fingerprint, transport)
    assert "synthetic-private-provider-payload" not in str(error.value)
    assert secrets.puts == 0
    assert seen == [URL + "/-/liveness"]


def test_cli_outputs_version_id_only_and_never_certificate_or_error_body(tmp_path, capsys):
    acm, secrets, root_path, fingerprint, transport, _ = fixture(tmp_path)
    sdk = SimpleNamespace(client=lambda service: {"acm": acm, "secretsmanager": secrets}[service])
    args = ["--environment", "dev", "--region", "us-east-1", "--certificate-arn", ARN,
            "--runner-url", URL, "--approved-root-file", str(root_path), "--approved-root-sha256", fingerprint]
    assert exporter.main(args, sdk=sdk, transport=transport) == 0
    output = capsys.readouterr()
    assert "synthetic-version-id" in output.out
    assert "BEGIN CERTIFICATE" not in output.out + output.err
    assert "gitlab.example.test" not in output.out + output.err


@pytest.mark.parametrize("failure", [False, True])
def test_cli_suppresses_sdk_parser_output_and_restores_logging(tmp_path, capsys, caplog, monkeypatch, failure):
    import json
    import logging

    from botocore.parsers import create_parser
    from botocore.session import get_session

    caplog.set_level(logging.DEBUG)
    acm, secrets, root_path, fingerprint, transport, _ = fixture(tmp_path)
    shape = get_session().get_service_model("secretsmanager").operation_model("GetSecretValue").output_shape
    previous = logging.root.manager.disable

    def read(**kwargs):
        response = create_parser("json").parse({
            "status_code": 200, "headers": {}, "body": json.dumps({"SecretString": secrets.value}).encode(),
        }, shape)
        if failure:
            raise RuntimeError(secrets.value)
        return response

    monkeypatch.setattr(secrets, "get_secret_value", read)
    sdk = SimpleNamespace(client=lambda service: {"acm": acm, "secretsmanager": secrets}[service])
    args = ["--environment", "dev", "--region", "us-east-1", "--certificate-arn", ARN,
            "--runner-url", URL, "--approved-root-file", str(root_path), "--approved-root-sha256", fingerprint]
    assert exporter.main(args, sdk=sdk, transport=transport) == (3 if failure else 0)
    output = capsys.readouterr()
    assert "BEGIN CERTIFICATE" not in output.out + output.err + caplog.text
    assert logging.root.manager.disable == previous
    logging.getLogger("botocore.parsers").debug("ca-sdk-logging-restored")
    assert "ca-sdk-logging-restored" in caplog.text


def test_unrelated_chain_certificate_is_never_added_to_trust(tmp_path):
    acm, secrets, root_path, fingerprint, transport, seen = fixture(tmp_path)
    _, unrelated_root = certificates()
    leaf = acm.get_certificate(CertificateArn=ARN)["Certificate"]
    acm.get_certificate = lambda **kwargs: {"Certificate": leaf, "CertificateChain": unrelated_root}
    with pytest.raises(exporter.CaExportError, match="certificate_not_verified"):
        export(acm, secrets, root_path, fingerprint, transport)
    assert secrets.puts == 0
    assert seen == []


def test_cli_provider_failure_does_not_print_private_certificate(tmp_path, capsys):
    acm, secrets, root_path, fingerprint, transport, _ = fixture(tmp_path)

    def failure(**kwargs):
        raise RuntimeError("synthetic-private-provider-payload")

    acm.get_certificate = failure
    sdk = SimpleNamespace(client=lambda service: {"acm": acm, "secretsmanager": secrets}[service])
    args = ["--environment", "dev", "--region", "us-east-1", "--certificate-arn", ARN,
            "--runner-url", URL, "--approved-root-file", str(root_path), "--approved-root-sha256", fingerprint]
    assert exporter.main(args, sdk=sdk, transport=transport) == 3
    output = capsys.readouterr()
    assert output.out == "" and output.err.strip() == "ca_provider_unavailable"
    assert "synthetic-private-provider-payload" not in output.err
    assert secrets.puts == 0


@pytest.fixture
def tls_route(tmp_path):
    """Real local TLS endpoint stands in for the byte-preserving SSM forward."""
    leaf, root, key = certificates(include_private_key=True)
    cert_path, key_path, root_path = (tmp_path / name for name in ("leaf.pem", "key.pem", "approved.pem"))
    cert_path.write_text(leaf)
    key_path.write_bytes(key)
    key_path.chmod(0o600)
    root_path.write_text(root)
    record = SimpleNamespace(status=200, body=b'{"status":"ok"}', requests=[], server_names=[])

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            record.requests.append({"path": self.path, "host": self.headers["Host"],
                                    "authorization": self.headers.get("Authorization"),
                                    "private_token": self.headers.get("PRIVATE-TOKEN")})
            self.send_response(record.status)
            self.send_header("Content-Length", str(len(record.body)))
            self.send_header("Location", "https://unrelated.example.test/")
            self.end_headers()
            self.wfile.write(record.body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    context.set_servername_callback(lambda connection, name, ctx: record.server_names.append(name))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    record.port = server.server_port
    record.root_path = root_path
    record.fingerprint = hashlib.sha256(root.encode()).hexdigest()
    record.acm = SimpleNamespace(get_certificate=lambda **kwargs: {"Certificate": leaf, "CertificateChain": root})
    record.secrets = FakeCaSecrets()
    try:
        yield record
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_ssm_loopback_retains_real_tls_hostname_root_host_and_no_credentials(tls_route, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://unrelated.example.test:1")
    result = exporter.export_ca(tls_route.acm, tls_route.secrets, "dev", ARN, URL,
                                tls_route.root_path, tls_route.fingerprint, ssm_local_port=tls_route.port)
    assert result["status"] == "exported" and tls_route.secrets.puts == 1
    assert tls_route.server_names == ["gitlab.example.test"]
    assert tls_route.requests == [{"path": "/gitlab/-/liveness", "host": "gitlab.example.test",
                                   "authorization": None, "private_token": None}]


@pytest.mark.parametrize("status,body", [(302, b'{"status":"ok"}'), (403, b'Forbidden'),
    (503, b'{"status":"failed"}'), (200, b'not-json'), (200, b'{"status":"failed"}'),
    (200, b'[{"status":"ok"}]'), (200, b'x' * 16385)])
def test_ssm_bad_liveness_or_redirect_refuses_before_any_ca_write(tls_route, status, body):
    tls_route.status, tls_route.body = status, body
    with pytest.raises(exporter.CaExportError, match="private_route_not_verified"):
        exporter.export_ca(tls_route.acm, tls_route.secrets, "dev", ARN, URL,
                           tls_route.root_path, tls_route.fingerprint, ssm_local_port=tls_route.port)
    assert tls_route.secrets.puts == 0 and len(tls_route.requests) == 1


def test_ssm_peer_from_wrong_ca_is_not_accepted_even_with_valid_acm_chain(tls_route, tmp_path):
    leaf, root = certificates()
    approved = tmp_path / "different-approved.pem"
    approved.write_text(root)
    acm = SimpleNamespace(get_certificate=lambda **kwargs: {"Certificate": leaf, "CertificateChain": root})
    with pytest.raises(exporter.CaExportError, match="ca_provider_unavailable"):
        exporter.export_ca(acm, tls_route.secrets, "dev", ARN, URL, approved,
                           hashlib.sha256(root.encode()).hexdigest(), ssm_local_port=tls_route.port)
    assert tls_route.secrets.puts == 0 and tls_route.requests == []


@pytest.mark.parametrize("port", [0, 443, 65536, -1, "8443", True])
def test_ssm_port_is_an_explicit_unprivileged_loopback_port(tmp_path, port):
    acm, secrets, root_path, fingerprint, _, _ = fixture(tmp_path)
    with pytest.raises(exporter.CaExportError, match="invalid_ssm_local_port"):
        exporter.export_ca(acm, secrets, "dev", ARN, URL, root_path, fingerprint, ssm_local_port=port)
    assert secrets.puts == 0


def test_ssm_route_cannot_be_replaced_by_an_injected_transport(tmp_path):
    acm, secrets, root_path, fingerprint, transport, _ = fixture(tmp_path)
    with pytest.raises(exporter.CaExportError, match="invalid_ssm_local_port"):
        exporter.export_ca(acm, secrets, "dev", ARN, URL, root_path, fingerprint, transport=transport, ssm_local_port=8443)
    assert secrets.puts == 0


def test_cli_ssm_route_uses_actual_tls_and_still_outputs_only_version(tls_route, capsys):
    sdk = SimpleNamespace(client=lambda service: {"acm": tls_route.acm, "secretsmanager": tls_route.secrets}[service])
    args = ["--environment", "dev", "--region", "us-east-1", "--certificate-arn", ARN,
            "--runner-url", URL, "--approved-root-file", str(tls_route.root_path),
            "--approved-root-sha256", tls_route.fingerprint, "--ssm-local-port", str(tls_route.port)]
    assert exporter.main(args, sdk=sdk) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == {"status": "exported", "version_id": "synthetic-version-id"}
    assert output.err == "" and tls_route.secrets.puts == 1
