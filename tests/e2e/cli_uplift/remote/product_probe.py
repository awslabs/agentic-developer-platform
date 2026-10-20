"""Read Product API schemas directly from each inventoried serving pod."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import urllib.request

import common
from tests.e2e.product_onboarding.product_profile_api import PROTECTED_SELECTIONS


PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
OPERATIONS = {
    ("/v1/products", "post"): "createProduct",
    ("/v1/products/{product_id}/projects/{project_id}", "get"): "getProfile",
    ("/v1/products/{product_id}/projects/{project_id}", "patch"): "updateProduct",
    ("/v1/products/{product_id}/projects/{project_id}/changes", "get"): "listChanges",
    (
        "/v1/products/{product_id}/projects/{project_id}/revisions/{revision}",
        "get",
    ): "getRevision",
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def _has_operation(paths, path, method, operation):
    methods = paths.get(path)
    entry = methods.get(method) if isinstance(methods, dict) else None
    return isinstance(entry, dict) and entry.get("operationId") == operation


def _schema(address, opener):
    request = urllib.request.Request(
        f"http://{address}:8080/openapi.json", method="GET"
    )
    try:
        with opener.open(request, timeout=10) as response:
            common.require(response.status == 200, "Product pod schema request failed")
            common.require(
                response.headers.get("Content-Type", "").split(";", 1)[0]
                == "application/json",
                "Product pod returned no JSON schema",
            )
            body = response.read(8 * 1024 * 1024 + 1)
        common.require(len(body) <= 8 * 1024 * 1024, "Product pod schema exceeds limit")
        schema = json.loads(body)
    except (OSError, ValueError, TypeError, urllib.error.HTTPError):
        raise common.RemoteError("Product pod schema is unavailable") from None
    common.require(
        isinstance(schema, dict)
        and isinstance(schema.get("openapi"), str)
        and schema["openapi"].startswith("3.")
        and isinstance(schema.get("info"), dict)
        and schema["info"].get("title") == "BedrockGateway"
        and isinstance(schema.get("paths"), dict)
        and all(
            _has_operation(schema["paths"], path, method, operation)
            for (path, method), operation in OPERATIONS.items()
        ),
        "Product pod process does not serve the selected API schema",
    )
    return hashlib.sha256(
        json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def execute(config, evidence):
    inventory = config.get("product_inventory")
    expected = config.get("expected_revision")
    common.require(
        config.get("product_cases") in PROTECTED_SELECTIONS
        and isinstance(expected, str)
        and re.fullmatch(r"[a-f0-9]{40}", expected)
        and isinstance(inventory, dict)
        and inventory.get("source_revision") == expected
        and isinstance(inventory.get("digest"), str)
        and re.fullmatch(r"sha256:[a-f0-9]{64}", inventory["digest"])
        and isinstance(inventory.get("pods"), list)
        and 0 < len(inventory["pods"]) <= 100,
        "Product process probe needs a pinned complete serving-pod inventory",
    )
    seen_uids, seen_addresses = set(), set()
    pods = inventory["pods"]
    for pod in pods:
        address = pod.get("address") if isinstance(pod, dict) else None
        try:
            parsed = ipaddress.IPv4Address(address)
        except (ValueError, ipaddress.AddressValueError):
            raise common.RemoteError(
                "Product process probe has no private pod address"
            ) from None
        common.require(
            isinstance(pod.get("uid"), str)
            and bool(pod["uid"])
            and pod["uid"] not in seen_uids
            and address not in seen_addresses
            and pod.get("digest") == inventory["digest"]
            and any(parsed in network for network in PRIVATE_NETWORKS),
            "Product process probe has an unowned or duplicate pod",
        )
        seen_uids.add(pod["uid"])
        seen_addresses.add(address)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    schemas = [
        {"uid": pod["uid"], "schema_sha256": _schema(pod["address"], opener)}
        for pod in pods
    ]
    common.require(
        len({item["schema_sha256"] for item in schemas}) == 1,
        "Product serving pods disagree on their process API schema",
    )
    evidence.update(
        success=True,
        stage="complete",
        source_revision=expected,
        product_cases=config["product_cases"],
        pods=schemas,
    )


if __name__ == "__main__":
    raise SystemExit(common.run_script(execute))
