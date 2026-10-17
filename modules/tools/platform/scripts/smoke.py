"""Authenticate through the façade and verify the deployed MCP release before publication."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        raise ValueError("Smoke endpoint redirected")


def request_json(opener, url, token, payload=None, gateway_url=None):
    request = Request(url, data=json.dumps(payload).encode() if payload is not None else None,
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                               **({"x-adp-expected-gateway-sha256": hashlib.sha256(gateway_url.encode()).hexdigest()}
                                  if gateway_url else {})})
    with opener.open(request, timeout=40) as response:
        if response.status != 200:
            raise ValueError("Smoke request did not complete successfully")
        body = response.read(262145)
    if len(body) > 262144:
        raise ValueError("Oversized smoke response")
    result = json.loads(body)
    if not isinstance(result, dict):
        raise ValueError("Invalid smoke response")
    return result


def discovery(opener, base_url, token, gateway_url):
    listing = request_json(opener, base_url + "/api/agent/tools?live=true", token)
    evidence = listing.get("discovery", {})
    if (not isinstance(evidence, dict)
            or evidence.get("gateway_url_sha256") != hashlib.sha256(gateway_url.encode()).hexdigest()
            or not isinstance(evidence.get("tools_list_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", evidence["tools_list_sha256"])):
        raise ValueError("Live discovery does not match the deployed gateway")
    return evidence["tools_list_sha256"]


def verify(opener, base_url, token, gateway_url):
    expected_digest = discovery(opener, base_url, token, gateway_url)
    request_id = str(uuid4())
    result = request_json(opener, base_url + "/api/agent/tools/call", token, {
        "tool": "websearch___search", "arguments": {"query": "example.com"}, "request_id": request_id,
    }, gateway_url=gateway_url)
    if (result.get("status") != "confirmed" or result.get("result_status") != "success"
            or result.get("request_id") != request_id or not result.get("receipt_id")
            or not result.get("execution_id")
            or result.get("gateway_url_sha256") != hashlib.sha256(gateway_url.encode()).hexdigest()):
        raise ValueError("Live search did not return a confirmed successful receipt")
    if discovery(opener, base_url, token, gateway_url) != expected_digest:
        raise ValueError("Live tools/list digest changed during smoke")
    return expected_digest


def target_revision(path):
    return target_revision_values([json.loads(line) for line in path.read_text().splitlines()])


def target_revision_values(targets):
    """Canonical revision for independently read target metadata, shared by release/evaluation."""
    values = []
    for target in targets:
        # MCP-server and OpenAPI targets carry a synchronization timestamp;
        # Lambda targets are never synchronized, so their last update is the
        # revision of the tool schema the gateway serves.
        try:
            if target.get("lastSynchronizedAt"):
                timestamp = datetime.fromisoformat(target["lastSynchronizedAt"])
            elif target.get("targetConfiguration", {}).get("mcp", {}).get("lambda"):
                timestamp = datetime.fromisoformat(target["updatedAt"])
            else:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ValueError("Target synchronization timestamp is unavailable or invalid") from None
        if timestamp.tzinfo is None:
            raise ValueError("Synchronization timestamp has no timezone")
        values.append((target["targetId"], timestamp.isoformat()))
    values.sort()
    if not values:
        raise ValueError("No synchronized targets")
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outputs", type=Path, required=True)
    parser.add_argument("--targets", type=Path, required=True)
    arguments = parser.parse_args()
    base_url = os.environ["ADP_TOOLS_SMOKE_GATEWAY_URL"]
    parsed = urlsplit(base_url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.port not in (None, 443)
            or parsed.path or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("Smoke gateway must be an HTTPS origin")
    refresh_token = os.environ["ADP_TOOLS_SMOKE_REFRESH_TOKEN"]
    if not refresh_token:
        raise ValueError("Protected smoke session required")
    outputs = json.loads(arguments.outputs.read_text())
    revision = target_revision(arguments.targets)
    auth_script = Path(__file__).resolve().parents[3] / "gateway/cli/bg-cognito-auth.sh"
    with tempfile.TemporaryDirectory(prefix="tools-smoke-", dir=os.environ.get("RUNNER_TEMP")) as directory:
        environment = {**os.environ, "HOME": directory, "BG_CONFIG_DIR": str(Path(directory) / ".bedrock-gateway")}
        environment.pop("ADP_TOOLS_SMOKE_REFRESH_TOKEN", None)
        subprocess.run(["bash", str(auth_script), "import", "--gateway-url", base_url + "/api"],
                       input=refresh_token + "\n", text=True, capture_output=True, check=True,
                       env=environment, timeout=90)
        token = subprocess.run(["bash", str(auth_script), "token"], capture_output=True,
                               text=True, check=True, env=environment, timeout=90).stdout.strip()
        if not token or any(character.isspace() for character in token):
            raise ValueError("Smoke authentication failed")
        digest = verify(build_opener(ProxyHandler({}), NoRedirects()), base_url, token, outputs["gateway_url"]["value"])
    print(json.dumps({"tools_list_sha256": digest, "target_sync_revision": revision}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Authenticated MCP smoke failed; release publication refused") from None
