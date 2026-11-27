"""Serving approval refuses foreign identity or certificate contents before writes."""

import base64
import copy
import importlib.util
import ipaddress
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

MODULE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "serving_csr", MODULE / "agent/skills/skypilot/scripts/approve_serving_csr.py"
)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


@pytest.fixture
def original():
    name = "mi-0123456789abcdef0"
    evidence = {
        "node_name": name,
        "node_uid": "original-node-uid",
        "provider_id": "eks-hybrid:///original/" + name,
        "advertised_ip": "192.0.2.10",
        "managed_instance_id": name,
    }
    node = {
        "kind": "Node",
        "metadata": {"name": name, "uid": evidence["node_uid"]},
        "spec": {"providerID": evidence["provider_id"]},
        "status": {
            "addresses": [{"type": "InternalIP", "address": evidence["advertised_ip"]}]
        },
    }
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def pem(*, ip=evidence["advertised_ip"], common="system:node:" + name, uri=False):
        sans = [x509.IPAddress(ipaddress.ip_address(ip)), x509.DNSName(name)]
        if uri:
            sans.append(x509.UniformResourceIdentifier("spiffe://foreign"))
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(
                x509.Name(
                    [
                        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "system:nodes"),
                        x509.NameAttribute(NameOID.COMMON_NAME, common),
                    ]
                )
            )
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .sign(key, hashes.SHA256())
        )
        return base64.b64encode(csr.public_bytes(serialization.Encoding.PEM)).decode()

    csr = {
        "apiVersion": "certificates.k8s.io/v1",
        "kind": "CertificateSigningRequest",
        "metadata": {
            "name": "csr-original",
            "uid": "csr-original-uid",
            "resourceVersion": "123",
        },
        "spec": {
            "signerName": helper.SIGNER,
            "username": "system:node:" + name,
            "groups": ["system:nodes", "system:authenticated"],
            "usages": ["digital signature", "key encipherment", "server auth"],
            "request": pem(),
        },
        "status": {},
    }
    return evidence, node, csr, pem


def test_valid_approval_uses_original_uid_and_resource_version(original):
    evidence, node, csr, _ = original
    writes = []

    def kube(*args, data=None):
        if args[:2] == ("get", "node"):
            return node
        if args[:2] == ("get", "csr"):
            return csr
        writes.append((args, data))
        return data

    assert helper.run(kube, evidence, "csr-original")["approved"] is False
    assert writes == []
    assert helper.run(kube, evidence, "csr-original", execute=True)["approved"] is True
    args, body = writes[0]
    assert args == (
        "replace",
        "--raw",
        "/apis/certificates.k8s.io/v1/certificatesigningrequests/csr-original/approval",
        "-f",
        "-",
    )
    assert body["metadata"] == csr["metadata"]
    assert body["spec"] == csr["spec"]
    assert csr["status"] == {}


@pytest.mark.parametrize(
    "fault",
    [
        "uid",
        "provider",
        "node_ip",
        "signer",
        "username",
        "groups",
        "usages",
        "approved",
        "denied",
        "certificate",
        "subject",
        "san",
        "uri",
        "signature",
    ],
)
def test_invalid_node_or_csr_refuses_before_approval(original, fault):
    evidence, node, csr, pem = copy.deepcopy(original)
    if fault == "uid":
        node["metadata"]["uid"] = "replacement"
    if fault == "provider":
        node["spec"]["providerID"] = "foreign"
    if fault == "node_ip":
        node["status"]["addresses"][0]["address"] = "192.0.2.99"
    if fault == "signer":
        csr["spec"]["signerName"] = "kubernetes.io/kube-apiserver-client"
    if fault == "username":
        csr["spec"]["username"] = "system:node:foreign"
    if fault == "groups":
        csr["spec"]["groups"].append("system:masters")
    if fault == "usages":
        csr["spec"]["usages"].append("client auth")
    if fault in {"approved", "denied"}:
        csr["status"]["conditions"] = [{"type": fault.title(), "status": "True"}]
    if fault == "certificate":
        csr["status"]["certificate"] = "issued"
    if fault == "subject":
        csr["spec"]["request"] = pem(common="system:node:foreign")
    if fault == "san":
        csr["spec"]["request"] = pem(ip="192.0.2.99")
    if fault == "uri":
        csr["spec"]["request"] = pem(uri=True)
    if fault == "signature":
        parsed = x509.load_pem_x509_csr(base64.b64decode(csr["spec"]["request"]))
        der = bytearray(parsed.public_bytes(serialization.Encoding.DER))
        der[-1] ^= 1
        altered = x509.load_der_x509_csr(bytes(der))
        csr["spec"]["request"] = base64.b64encode(
            altered.public_bytes(serialization.Encoding.PEM)
        ).decode()
    writes = []

    def kube(*args, data=None):
        if args[:2] == ("get", "node"):
            return node
        if args[:2] == ("get", "csr"):
            return csr
        writes.append(data)

    with pytest.raises(ValueError):
        helper.run(kube, evidence, "csr-original", execute=True)
    assert writes == []


def test_node_replacement_between_validation_and_approval_refuses(original):
    evidence, node, csr, _ = original
    reads, writes = [], []

    def kube(*args, data=None):
        if args[:2] == ("get", "node"):
            reads.append(True)
            result = copy.deepcopy(node)
            if len(reads) > 1:
                result["metadata"]["uid"] = "replacement"
            return result
        if args[:2] == ("get", "csr"):
            return csr
        writes.append(data)

    with pytest.raises(ValueError, match="identity changed"):
        helper.run(kube, evidence, "csr-original", execute=True)
    assert writes == []
