"""Read Product API schemas directly from each inventoried serving pod."""

from __future__ import annotations

import errno
import hashlib
import ipaddress
import json
import re
import socket
import time
import urllib.error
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


# Attempt budget for one pod's schema read. The first window is the original
# one; the two wider retries exist only for a cold worker's first schema build,
# and the whole dispatch stays well inside its SSM timeout.
ATTEMPTS = (10, 30, 30)
RETRY_PAUSE = 2
CONNECT_TIMEOUT = 3


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def _has_operation(paths, path, method, operation):
    methods = paths.get(path)
    entry = methods.get(method) if isinstance(methods, dict) else None
    return isinstance(entry, dict) and entry.get("operationId") == operation


def _failure(error):
    """Name a transport failure WITHOUT quoting anything the peer sent.

    Evidence may never carry provider bytes -- a response body or an error
    string can hold a token -- so only values the standard library itself
    produced are published: the exception class, the errno symbol and the
    HTTP status code. `common.output_diagnostic` keeps the same bargain for
    CLI output, and it is the difference between "unavailable" (which forces
    the next repair to guess) and ECONNREFUSED / TimeoutError / http_status.
    """
    if isinstance(error, urllib.error.HTTPError):
        return f"http_status={error.code}"
    if isinstance(error, urllib.error.URLError) and isinstance(
        error.reason, BaseException
    ):
        return "URLError/" + _failure(error.reason)
    symbol = (
        errno.errorcode.get(error.errno)
        if isinstance(error, OSError) and error.errno
        else None
    )
    return type(error).__name__ + (f"/{symbol}" if symbol else "")


def _reachable(address):
    """Did the TCP port answer at all? Separates the network from the process.

    A dropped SYN (a closed path to the pod) and a slow first read both surface
    as a bare `TimeoutError` through urllib, which is exactly the ambiguity that
    decides whether the next step is a harness fix or an environment
    prerequisite. One bounded connect-only probe, no bytes sent or read.
    """
    try:
        with socket.create_connection((address, 8080), timeout=CONNECT_TIMEOUT):
            return "tcp=open"
    except OSError as error:
        return "tcp=" + _failure(error)


def _read(address, opener, timeout):
    request = urllib.request.Request(
        f"http://{address}:8080/openapi.json", method="GET"
    )
    with opener.open(request, timeout=timeout) as response:
        common.require(response.status == 200, "Product pod schema request failed")
        common.require(
            response.headers.get("Content-Type", "").split(";", 1)[0]
            == "application/json",
            "Product pod returned no JSON schema",
        )
        body = response.read(8 * 1024 * 1024 + 1)
    common.require(len(body) <= 8 * 1024 * 1024, "Product pod schema exceeds limit")
    return json.loads(body)


def _schema(address, opener):
    """One pod's served schema, or a refusal that names why it never arrived.

    The first `/openapi.json` of a process is also that worker's first schema
    BUILD over the whole route table, so a single 10 s window can expire on a
    cold worker that is otherwise serving. The retry widens only the wait: every
    attempt must still return the selected Product schema, and a pod that
    answers with the wrong one is still refused below.
    """
    schema, failures = None, []
    for attempt, timeout in enumerate(ATTEMPTS, start=1):
        try:
            schema = _read(address, opener, timeout)
            break
        except (OSError, ValueError, TypeError) as error:
            failures.append(f"attempt{attempt}/{timeout}s={_failure(error)}")
            if attempt < len(ATTEMPTS):
                time.sleep(RETRY_PAUSE)
    if schema is None:
        raise common.RemoteError(
            "Product pod schema is unavailable: "
            + ", ".join([*failures, _reachable(address)])
        ) from None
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
