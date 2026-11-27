#!/usr/bin/env python3
"""Approve one pending serving CSR bound to the original operation's node.

The evidence file must come from the original execution's verified node receipt,
not from the CSR being considered. Uses the existing authenticated kubeconfig.
"""

import argparse
import base64
import copy
import datetime
import ipaddress
import json
import re
import subprocess
from pathlib import Path

from cryptography import x509
from cryptography.x509.oid import ExtensionOID, NameOID

SIGNER = "kubernetes.io/kubelet-serving"


def require(value, message):
    if not value:
        raise ValueError(message)


def validate_node(node, evidence):
    require(
        set(evidence)
        == {
            "node_name",
            "node_uid",
            "provider_id",
            "advertised_ip",
            "managed_instance_id",
        },
        "Use the original node identity receipt",
    )
    name = evidence["managed_instance_id"]
    require(
        isinstance(name, str)
        and re.fullmatch(r"mi-[a-f0-9]{10}(?:[a-f0-9]{7})?", name),
        "Invalid original SSM identity",
    )
    require(
        evidence["node_name"] == name, "Node name differs from original SSM identity"
    )
    require(
        bool(evidence["node_uid"]) and bool(evidence["provider_id"]),
        "Original UID and provider ID are required",
    )
    address = str(ipaddress.ip_address(evidence["advertised_ip"]))
    require(
        node.get("kind") == "Node"
        and node.get("metadata", {}).get("name") == name
        and node["metadata"].get("uid") == evidence["node_uid"]
        and not node["metadata"].get("deletionTimestamp")
        and node.get("spec", {}).get("providerID") == evidence["provider_id"],
        "Original operation node identity changed",
    )
    require(
        any(
            a.get("address") == address and a.get("type") == "InternalIP"
            for a in node.get("status", {}).get("addresses", [])
        ),
        "Node does not advertise the original trusted IP",
    )
    return name, address


def approval(csr, node, evidence):
    name, address = validate_node(node, evidence)
    metadata, spec, status = (
        csr.get("metadata", {}),
        csr.get("spec", {}),
        csr.get("status", {}),
    )
    require(
        csr.get("apiVersion") == "certificates.k8s.io/v1"
        and csr.get("kind") == "CertificateSigningRequest"
        and re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", metadata.get("name", ""))
        and metadata.get("uid")
        and metadata.get("resourceVersion")
        and not metadata.get("deletionTimestamp"),
        "CSR identity is incomplete or terminating",
    )
    require(
        spec.get("signerName") == SIGNER,
        "Only kubelet serving certificates are allowed",
    )
    require(
        spec.get("username") == "system:node:" + name,
        "CSR authenticated node identity differs",
    )
    require(
        sorted(spec.get("groups", [])) == ["system:authenticated", "system:nodes"],
        "CSR authenticated groups differ",
    )
    usages = spec.get("usages", [])
    require(
        len(usages) == len(set(usages))
        and set(usages)
        in (
            {"digital signature", "server auth"},
            {"digital signature", "key encipherment", "server auth"},
        ),
        "Unexpected certificate usages",
    )
    require(
        not status.get("certificate") and not status.get("conditions"),
        "CSR is not pending and undecided",
    )
    raw = base64.b64decode(spec.get("request", ""), validate=True)
    require(len(raw) <= 16384, "CSR exceeds supported size")
    request = x509.load_pem_x509_csr(raw)
    require(request.is_signature_valid, "CSR public-key signature is invalid")
    require(
        len(request.subject) == 2
        and request.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        == [x509.NameAttribute(NameOID.COMMON_NAME, "system:node:" + name)]
        and request.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
        == [x509.NameAttribute(NameOID.ORGANIZATION_NAME, "system:nodes")],
        "CSR subject differs from authenticated node",
    )
    require(
        len(request.extensions) == 1
        and request.extensions[0].oid == ExtensionOID.SUBJECT_ALTERNATIVE_NAME,
        "Only node SAN extensions are allowed",
    )
    sans = request.extensions.get_extension_for_oid(
        ExtensionOID.SUBJECT_ALTERNATIVE_NAME
    ).value
    require(
        all(isinstance(san, (x509.DNSName, x509.IPAddress)) for san in sans),
        "Unexpected SAN type",
    )
    ips = sans.get_values_for_type(x509.IPAddress)
    dns = sans.get_values_for_type(x509.DNSName)
    require(
        ips == [ipaddress.ip_address(address)] and dns in ([], [name]),
        "CSR SANs differ from original node address/name",
    )
    result = copy.deepcopy(csr)
    now = (
        datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    )
    result.setdefault("status", {})["conditions"] = [
        {
            "type": "Approved",
            "status": "True",
            "reason": "SuperplaneOriginalNode",
            "message": "Validated original operation node identity, authenticated requester, signature and SANs",
            "lastUpdateTime": now,
            "lastTransitionTime": now,
        }
    ]
    return result


def run(kube, evidence, csr_name, *, execute=False):
    require(
        re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", csr_name),
        "Provide an exact CSR name",
    )
    node = kube("get", "node", evidence["node_name"], "-o", "json")
    csr = kube("get", "csr", csr_name, "-o", "json")
    require(
        csr.get("metadata", {}).get("name") == csr_name,
        "CSR read returned another name",
    )
    approved = approval(csr, node, evidence)
    if execute:
        # Recheck original node identity immediately before the version-fenced
        # approval update. Kubernetes rejects a changed CSR UID/resourceVersion.
        validate_node(
            kube("get", "node", evidence["node_name"], "-o", "json"), evidence
        )
        observed = kube(
            "replace",
            "--raw",
            "/apis/certificates.k8s.io/v1/certificatesigningrequests/"
            + csr_name
            + "/approval",
            "-f",
            "-",
            data=approved,
        )
        require(
            observed.get("metadata", {}).get("uid") == csr["metadata"]["uid"]
            and any(
                c.get("type") == "Approved" and c.get("status") == "True"
                for c in observed.get("status", {}).get("conditions", [])
            ),
            "Approval readback differs",
        )
    return {
        "csr": csr_name,
        "csr_uid": csr["metadata"]["uid"],
        "node_uid": node["metadata"]["uid"],
        "approved": execute,
        "validated": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True)
    parser.add_argument("--node-evidence", type=Path, required=True)
    parser.add_argument("--csr", required=True)
    parser.add_argument("--approve", action="store_true")
    args = parser.parse_args()

    def kube(*command, data=None):
        result = subprocess.run(
            ["kubectl", "--context", args.context, *command],
            input=json.dumps(data) if data is not None else None,
            text=True,
            capture_output=True,
            check=True,
            timeout=30,
        )
        return json.loads(result.stdout)

    print(
        json.dumps(
            run(
                kube,
                json.loads(args.node_evidence.read_text()),
                args.csr,
                execute=args.approve,
            )
        )
    )


if __name__ == "__main__":
    main()
