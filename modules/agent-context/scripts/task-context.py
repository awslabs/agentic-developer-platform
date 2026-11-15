"""Prepare or inspect bounded Task Context through the existing Gateway API."""

import argparse
import json
import os
import sys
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
    action.add_argument("--mcp", action="store_true", help="Serve Task-scoped MCP tools on stdio")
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
        document = request_context(
            options.gateway_url,
            options.product_id,
            token,
            task_id=options.task_id,
            package_id=options.package_id,
            max_tokens=options.max_tokens,
        )
    except (HTTPError, URLError, ValueError) as error:
        print(f"Context unavailable ({getattr(error, 'code', 'transport')})", file=sys.stderr)
        return 1
    print(json.dumps(document, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
