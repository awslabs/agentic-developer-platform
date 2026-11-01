"""Offline fixtures for runtime-only runner secrets and strict CA loading."""

import importlib.util
import json
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

MODULE = Path(__file__).resolve().parents[1] / "bootstrap" / "load_credentials.py"
SPEC = importlib.util.spec_from_file_location("load_credentials", MODULE)
loader = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(loader)


def certificate(common_name, *, expired=False):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=30))
            .not_valid_after(now - timedelta(days=1) if expired else now + timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode()


class FakeSecrets:
    def __init__(self, token, ca):
        self.objects = {
            "token-arn": {"SecretString": json.dumps(token), "VersionId": "operation-id"},
            "ca-arn": {"SecretString": ca},
        }
        self.calls = []

    def get_secret_value(self, **kwargs):
        self.calls.append(kwargs)
        return self.objects[kwargs["SecretId"]]


class VerifiedConnection:
    def __init__(self, ca, *, code=200):
        self.ca = ca
        self.code = code
        self.options = None

    def __call__(self, hostname, *, context, timeout):
        self.options = (hostname, timeout, context)
        return self

    def request(self, method, path, *, body, headers):
        if (method, path, body) != ("POST", "/gitlab/api/v4/runners/verify", "token=glrt-synthetic-canary"):
            raise AssertionError("invalid verification request")
        if headers != {"Content-Type": "application/x-www-form-urlencoded"}:
            raise AssertionError("invalid verification headers")

    def getresponse(self):
        with tempfile.TemporaryDirectory() as temporary:
            leaf = Path(temporary) / "leaf.pem"
            roots = Path(temporary) / "roots.pem"
            leaf.write_text(self.ca)
            for certificate in self.options[2].get_ca_certs(binary_form=True):
                roots.write_bytes(x509.load_der_x509_certificate(certificate).public_bytes(serialization.Encoding.PEM))
            result = subprocess.run(["openssl", "verify", "-CAfile", str(roots),
                                     "-verify_hostname", self.options[0], str(leaf)],
                                    capture_output=True, check=False)
            if result.returncode:
                raise OSError("synthetic TLS verification failed")
        return type("Reply", (), {"status": self.code})()

    def close(self):
        pass


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.output = Path(self.temporary.name)
        self.ca = certificate("gitlab.example.test")
        self.token = {
            "schema_version": 1, "group_id": 42, "tenant_id": "tenant-example", "runner_id": 101,
            "generation": 1, "runner_url": "https://gitlab.example.test/gitlab",
            "tag_list": ["adp-group-42"], "access_level": "ref_protected",
            "token": "glrt-synthetic-canary", "operation_id": "operation-id",
            "token_expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        }
        self.secrets = FakeSecrets(self.token, self.ca)
        self.client = VerifiedConnection(self.ca)

    def run_loader(self, **changes):
        options = dict(secrets=self.secrets, group_id=42, tenant_id="tenant-example",
                       runner_url="https://gitlab.example.test/gitlab", tags=["adp-group-42"],
                       access_level="ref_protected", token_arn="token-arn", ca_arn="ca-arn",
                       output_dir=self.output, connection_factory=self.client)
        options.update(changes)
        loader.load(**options)

    def test_verified_secret_is_written_only_after_tls_check(self):
        self.run_loader()
        self.assertEqual((self.output / "runner-token").read_text(), "glrt-synthetic-canary")
        self.assertEqual((self.output / "ca.pem").read_text(), self.ca)
        self.assertEqual(stat.S_IMODE((self.output / "runner-token").stat().st_mode), 0o400)
        self.assertEqual(self.secrets.calls, [
            {"SecretId": "token-arn", "VersionStage": "AWSCURRENT"},
            {"SecretId": "ca-arn", "VersionStage": "AWSCURRENT"},
        ])
        self.assertEqual(self.client.options[:2], ("gitlab.example.test", 10))

    def test_wrong_group_and_secret_version_are_rejected(self):
        for change in ({"group_id": 43}, {"tags": ["adp-group-43"]}):
            with self.subTest(change=change), self.assertRaisesRegex(loader.BootstrapError, "runner_secret_not_verified"):
                self.run_loader(**change)
        self.secrets.objects["token-arn"]["VersionId"] = "other-version"
        with self.assertRaisesRegex(loader.BootstrapError, "runner_secret_not_verified"):
            self.run_loader()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_wrong_or_expired_ca_cannot_activate_runner(self):
        for ca in (certificate("different-root"), certificate("gitlab.example.test", expired=True), ""):
            self.secrets.objects["ca-arn"]["SecretString"] = ca
            with self.subTest(ca=ca[:15]), self.assertRaises(loader.BootstrapError):
                self.run_loader()
            self.assertEqual(list(self.output.iterdir()), [])

    def test_redirect_refused_before_token_write(self):
        self.client.code = 302
        with self.assertRaisesRegex(loader.BootstrapError, "private_runner_not_verified"):
            self.run_loader()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_http_and_unexpected_path_refused_without_fetch(self):
        for url in ("http://gitlab.example.test/gitlab", "https://gitlab.example.test/other",
                    "https://gitlab.example.test:8443/gitlab", "https://gitlab.example.test:invalid/gitlab",
                    "https://user@gitlab.example.test/gitlab"):
            with self.subTest(url=url), self.assertRaisesRegex(loader.BootstrapError, "runner_url_not_verified"):
                self.run_loader(runner_url=url)
        self.assertEqual(self.secrets.calls, [])

    def test_missing_ca_secret_and_invalid_token_are_safe(self):
        self.secrets.objects.pop("ca-arn")
        with self.assertRaisesRegex(loader.BootstrapError, "runtime_secret_load_failed"):
            self.run_loader()
        self.secrets.objects["ca-arn"] = {"SecretString": self.ca}
        self.token["token"] = "unexpected\u2603token"
        self.secrets.objects["token-arn"]["SecretString"] = json.dumps(self.token)
        with self.assertRaisesRegex(loader.BootstrapError, "runner_secret_not_verified"):
            self.run_loader()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_mount_must_be_empty(self):
        (self.output / "existing").write_text("fixture")
        with self.assertRaisesRegex(loader.BootstrapError, "secret_mount_not_empty"):
            self.run_loader()
        self.assertFalse((self.output / "runner-token").exists())


if __name__ == "__main__":
    unittest.main()
