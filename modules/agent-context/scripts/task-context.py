"""Prepare or inspect bounded Task Context through the existing Gateway API."""

import argparse
import copy
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


def request_context(
    gateway_url, product_id, token, *, task_id=None, package_id=None, max_tokens=4000
):
    if bool(task_id) == bool(package_id):
        raise ValueError("Specify either a task to prepare or a package to read")
    base = gateway_url.rstrip("/") + "/agent-context/products/" + quote(product_id, safe="")
    if task_id:
        path = base + "/prepare"
        payload = json.dumps({"task_id": task_id, "max_tokens": max_tokens}).encode("utf-8")
        method = "POST"
    else:
        path = base + "/prepared/" + quote(package_id, safe="")
        payload = None
        method = "GET"
    request = Request(
        path,
        data=payload,
        method=method,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def bind_prepared(gateway_url, product_id, token, package_id, *, existing_artifact_ids=(), existing_binding=None):
    """Return a pre-admission input reference; the caller submits it with the task."""
    if existing_binding is None and len(existing_artifact_ids) >= 4:
        return {"status": "omitted", "reason": "artifact_slots_full"}
    if existing_binding is not None and (
        existing_binding.get("status") != "bound"
        or existing_binding.get("package_id") != package_id
        or existing_binding.get("product_id") != product_id
        or (len(existing_artifact_ids) >= 4 and existing_binding.get("artifact_id") not in existing_artifact_ids)
    ):
        raise ValueError("Existing Product evidence binding is incompatible")
    try:
        package = request_context(gateway_url, product_id, token, package_id=package_id)
    except HTTPError as error:
        if existing_binding is not None or error.code not in {404, 409, 502, 503, 504}:
            raise
        return {"status": "omitted", "reason": "prepared_evidence_unavailable"}
    except (URLError, TimeoutError, ConnectionError):
        if existing_binding is not None:
            raise
        return {"status": "omitted", "reason": "prepared_evidence_unavailable"}
    content = package["content"]
    serialized = json.dumps(package, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    content_bytes = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    expiry = datetime.fromisoformat(package["expires_at"])
    if (
        package["package_id"] != package_id
        or content["product_id"] != product_id
        or len(serialized) > 65536
        or expiry.tzinfo is None
        or expiry.astimezone(UTC) <= datetime.now(UTC)
        or hashlib.sha256(content_bytes).hexdigest() != package["digest"]
    ):
        raise ValueError("Prepared Product evidence is unavailable")
    if existing_binding is not None:
        if any(existing_binding.get(key) != value for key, value in {
            "content_sha256": hashlib.sha256(serialized).hexdigest(),
            "source_revisions": content["source_revisions"],
            "configuration_revision": content["configuration_revision"],
            "source_task_id": content["task_id"],
            "expires_at": package["expires_at"],
        }.items()):
            raise ValueError("Existing Product evidence binding no longer matches the package")
        return copy.deepcopy(existing_binding)
    boundary = "adp-task-context-" + os.urandom(12).hex()
    metadata = json.dumps({
        "schema_version": "1.0", "content_type": "application/json",
        "content_sha256": hashlib.sha256(serialized).hexdigest(),
        "content_length": len(serialized),
    }).encode("utf-8")
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"metadata\"\r\nContent-Type: application/json\r\n\r\n".encode()
        + metadata
        + f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"content\"; filename=\"product-context.json\"\r\nContent-Type: application/json\r\n\r\n".encode()
        + serialized + f"\r\n--{boundary}--\r\n".encode()
    )
    request = Request(
        gateway_url.rstrip("/") + "/v1/task-artifacts", data=body, method="POST",
        headers={"Authorization": "Bearer " + token, "Content-Type": "multipart/form-data; boundary=" + boundary},
    )
    try:
        with urlopen(request, timeout=30) as response:
            uploaded = json.load(response)
    except HTTPError as error:
        if error.code not in {502, 503, 504}:
            raise
        return {"status": "omitted", "reason": "prepared_evidence_unavailable"}
    except (URLError, TimeoutError, ConnectionError):
        return {"status": "omitted", "reason": "prepared_evidence_unavailable"}
    if uploaded["content_sha256"] != hashlib.sha256(serialized).hexdigest():
        raise ValueError("Task artifact does not match the prepared package")
    return {
        "status": "bound", "artifact_id": uploaded["artifact_id"],
        "content_sha256": uploaded["content_sha256"],
        "package_id": package["package_id"], "source_revisions": content["source_revisions"],
        "configuration_revision": content["configuration_revision"], "expires_at": package["expires_at"],
        "product_id": product_id, "source_task_id": content["task_id"],
    }


def attach_before_submit(submit, binding):
    """Attach only to a new request, before admission computes its immutable input digest."""
    if binding["status"] != "bound":
        return copy.deepcopy(submit)
    expiry = datetime.fromisoformat(binding["expires_at"])
    if expiry.tzinfo is None or expiry.astimezone(UTC) <= datetime.now(UTC):
        raise ValueError("Prepared Product evidence is unavailable")
    if "input_digest" in submit or "task_id" in submit:
        raise ValueError("Cannot change frozen task input")
    if submit.get("product_id") != binding["product_id"]:
        raise ValueError("Prepared package belongs to another Product")
    artifacts = submit.get("artifact_ids", [])
    if "product_context" in submit.get("inputs", {}):
        expected = {key: binding[key] for key in (
            "artifact_id", "content_sha256", "package_id", "product_id", "source_task_id",
            "source_revisions", "configuration_revision", "expires_at",
        )}
        if (submit["inputs"]["product_context"] != expected
                or artifacts.count(binding["artifact_id"]) != 1 or len(artifacts) > 4):
            raise ValueError("Cannot change existing Product evidence binding")
        return copy.deepcopy(submit)
    if len(artifacts) >= 4 or binding["artifact_id"] in artifacts:
        raise ValueError("No free artifact slot for prepared package")
    result = copy.deepcopy(submit)
    result["artifact_ids"] = [*artifacts, binding["artifact_id"]]
    result.setdefault("inputs", {})["product_context"] = {
        key: binding[key] for key in (
            "artifact_id", "content_sha256", "package_id", "product_id", "source_task_id",
            "source_revisions", "configuration_revision", "expires_at",
        )
    }
    return result


def make_mcp_server(gateway_url, product_id, task_id, token):
    from mcp.server import FastMCP

    server = FastMCP("task-context")

    @server.tool(name="knowledge___prepare")
    def prepare(max_tokens: int = 4000) -> dict:
        """Prepare bounded evidence for the already-bound Task and Product."""
        return request_context(
            gateway_url, product_id, token, task_id=task_id, max_tokens=max_tokens
        )

    @server.tool(name="knowledge___read_prepared")
    def read_prepared(package_id: str) -> dict:
        """Revalidate and read an existing package under current Task authority."""
        return request_context(gateway_url, product_id, token, package_id=package_id)

    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway-url", required=True, help="Trusted Gateway API base URL")
    parser.add_argument("--product-id", required=True, help="Product bound to the Task")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--task-id", help="Prepare context for this owned Task")
    action.add_argument("--package-id", help="Read and revalidate a prepared package")
    action.add_argument("--bind-package-id", help="Upload a verified package before submitting the next task")
    action.add_argument("--mcp", action="store_true", help="Serve Task-scoped MCP tools on stdio")
    parser.add_argument("--existing-artifact-id", action="append", default=[], help="An artifact already reserved for the next task")
    parser.add_argument("--max-tokens", type=int, default=4000)
    options = parser.parse_args(argv)
    token = os.environ.get("ADP_TASK_ACCESS_TOKEN")
    if not token:
        parser.error("Set ADP_TASK_ACCESS_TOKEN to an authorized Task API access token")
    if options.mcp:
        task_id = os.environ.get("ADP_TASK_ID")
        if not task_id:
            parser.error("Set ADP_TASK_ID to the Task bound to this MCP session")
        make_mcp_server(options.gateway_url, options.product_id, task_id, token).run(
            transport="stdio"
        )
        return 0
    try:
        document = (bind_prepared(options.gateway_url, options.product_id, token, options.bind_package_id,
                                  existing_artifact_ids=options.existing_artifact_id)
                    if options.bind_package_id else request_context(
                        options.gateway_url, options.product_id, token, task_id=options.task_id,
                        package_id=options.package_id, max_tokens=options.max_tokens))
    except (HTTPError, URLError, ValueError) as error:
        print(f"Context unavailable ({getattr(error, 'code', 'transport')})", file=sys.stderr)
        return 1
    print(json.dumps(document, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
