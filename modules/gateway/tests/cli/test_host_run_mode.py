"""The installed CLI's Dev Box binding against an isolated loopback adapter."""

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

CLI = Path(__file__).parents[2] / "cli/adp"
RUN_ID = "12345678-1234-1234-1234-123456789abc"
TOKEN = "a" * 64
PLAN_HASH = "b" * 64


@pytest.fixture
def adapter(tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.command, self.path, dict(self.headers)))
            if self.path.startswith("/products?"):
                result = {"items": [], "next_cursor": None}
            elif self.path == "/products/p-1/projects/j-1":
                result = {
                    "schema_version": "1.0",
                    "product_id": "p-1",
                    "project_id": "j-1",
                    "revision": 3,
                    "product": {"id": "p-1", "name": "Fixture"},
                    "project": {"id": "j-1"},
                    "delivery_home_repository": None,
                    "delivery_home_implied": True,
                }
            elif self.path == "/agent/orchestration/projects/j-1/budget":
                result = {
                    "product_id": "p-1",
                    "project_id": "j-1",
                    "budget_usd": None,
                    "spent_usd": 0,
                    "reserved_usd": 0,
                    "available_usd": None,
                    "accounting_status": "current",
                    "flows": [],
                }
            elif self.path == "/github/status":
                result = {
                    "connections": [
                        {
                            "installation_id": 42,
                            "account_login": "example",
                            "repositories": ["example/project"],
                            "repository_details": [{"full_name": "example/project", "repository_id": 1234}],
                            "verification": {"repositories_live": True},
                        }
                    ]
                }
            elif self.path.startswith("/agent/orchestration/flows?"):
                result = {"flows": [], "total": 0, "limit": 20, "offset": 0}
            elif self.path == "/agent/orchestration/flows/flow-1/plans":
                result = [
                    {
                        "version": 1,
                        "plan_hash": PLAN_HASH,
                        "accepted_by_decision_id": "decision-1",
                        "superseded_at": None,
                        "created_at": "2026-01-01T00:00:00Z",
                        "plan_document": {"flow_slug": "example"},
                    }
                ]
            elif self.path == "/agent/orchestration/flows/flow-2/plans":
                result = [
                    {
                        "version": 1,
                        "plan_hash": PLAN_HASH,
                        "accepted_by_decision_id": None,
                        "superseded_at": None,
                        "created_at": "2026-01-01T00:00:00Z",
                        "plan_document": {"flow_slug": "example"},
                    }
                ]
            elif self.path == "/agent/orchestration/flows/flow-1/decisions":
                result = [{"id": "decision-1", "actor_kind": "human", "kind": "plan_accepted"}]
            elif self.path == "/agent/orchestration/flows/flow-1":
                result = {"flow_id": "flow-1", "title": "Example", "state": "pending", "nodes": [], "cost": None}
            else:
                self.send_error(404)
                return
            payload = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.command, self.path, dict(self.headers), body))
            if self.path == "/agent/orchestration/flows/drafts/preview":
                result = {"would_register": True, "wrote_nothing": True, "plan_hash": PLAN_HASH, "plan_hash_is_bindable": True}
                status = 200
            elif self.path == "/agent/orchestration/flows/drafts":
                result = {"flow_id": "example-flow", "plan_hash": PLAN_HASH, "plan_version": 1}
                status = 201
            else:
                self.send_error(404)
                return
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "ADP_CREW_TOOLS_URL": f"http://127.0.0.1:{server.server_port}",
        "ADP_CREW_TOOLS_TOKEN": TOKEN,
        "ADP_CREW_RUN_ID": RUN_ID,
    }
    for key in ("ADP_DEPLOYMENT", "ADP_DEPLOYMENT_ID", "ADP_TENANT", "ADP_TENANT_ID"):
        env.pop(key, None)
    try:
        yield env, requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def command(env, *args):
    return subprocess.run(["bash", str(CLI), *args], env=env, text=True, capture_output=True, timeout=15)


@pytest.fixture
def host_run_scenario(adapter):
    env, requests = adapter
    plan = Path(env["HOME"]) / "plan.json"
    plan.write_text(json.dumps({"flow_slug": "example-flow", "org_id": "tenant-a", "nodes": []}))
    return env, requests, plan


def test_host_run_read_register_and_refuse_human_actions(host_run_scenario):
    env, requests, plan = host_run_scenario
    status = command(env, "status")
    products = command(env, "product", "list", "--json")
    flows = command(env, "flow", "list", "--json")
    created = command(env, "flow", "create", "--file", str(plan), "--json")

    assert status.returncode == 0 and RUN_ID in status.stdout
    assert products.returncode == 0 and json.loads(products.stdout)["status"] == "ok"
    assert flows.returncode == 0 and json.loads(flows.stdout)["status"] == "ok"
    assert created.returncode == 4, (created.stdout, created.stderr)
    assert json.loads(created.stdout)["detail"]["flow_id"] == "example-flow"
    assert json.loads(created.stdout)["detail"]["accepted"] is False
    assert [request[1].split("?", 1)[0] for request in requests] == [
        "/products",
        "/agent/orchestration/flows",
        "/agent/orchestration/flows/drafts/preview",
        "/agent/orchestration/flows/drafts",
    ]
    assert all(request[2]["X-Agent-Runid"] == RUN_ID and request[2]["Authorization"] == f"Bearer {TOKEN}" for request in requests)
    assert all(request[3]["flow_slug"] == "example-flow" for request in requests[2:])

    request_count = len(requests)
    login = command(env, "login")
    approve = command(env, "flow", "gate", "approve", "example-flow", "--yes", "--expect-plan-hash", PLAN_HASH)
    reject = command(env, "flow", "gate", "reject", "example-flow", "--yes", "--expect-plan-hash", PLAN_HASH)
    for result in (login, approve, reject):
        assert result.returncode == 2
        assert "laptop" in result.stderr.lower() and "dashboard" in result.stderr.lower()
    assert len(requests) == request_count
    assert not (Path(env["HOME"]) / ".bedrock-gateway/tokens.json").exists()


def test_status_product_and_flow_use_host_run_without_laptop_session(adapter):
    env, requests = adapter
    status = command(env, "status")
    products = command(env, "product", "list", "--json")
    flows = command(env, "flow", "list", "--json")

    assert status.returncode == 0, status.stderr
    assert RUN_ID in status.stdout and "Host run" in status.stdout
    # The box has no deployment registry; host run must not print the laptop
    # "No ADP deployment is configured" diagnostic ahead of its answer.
    assert "No ADP deployment" not in status.stderr, status.stderr
    status_json = command(env, "status", "--json")
    assert status_json.returncode == 0 and json.loads(status_json.stdout) == {"mode": "host-run", "run_id": RUN_ID}
    assert "No ADP deployment" not in status_json.stderr, status_json.stderr
    assert products.returncode == 0, products.stderr
    assert flows.returncode == 0, flows.stderr
    assert json.loads(products.stdout)["status"] == "ok"
    assert json.loads(flows.stdout)["status"] == "ok"
    assert [path.split("?", 1)[0] for _, path, _ in requests] == ["/products", "/agent/orchestration/flows"]
    assert all(headers["X-Agent-Runid"] == RUN_ID and headers["Authorization"] == f"Bearer {TOKEN}" for _, _, headers in requests)
    assert not (Path(env["HOME"]) / ".bedrock-gateway/tokens.json").exists()


def test_flow_plans_and_watch_use_only_owner_read_routes(adapter):
    env, requests = adapter
    plans = command(env, "flow", "plans", "flow-1", "--json")
    show = command(env, "flow", "show", "flow-1", "--json")
    watch = command(env, "flow", "watch", "flow-1", "--once", "--json")
    assert plans.returncode == 0, plans.stderr
    assert show.returncode == 0, show.stderr
    assert watch.returncode == 0, watch.stderr
    assert json.loads(plans.stdout)["detail"]["acceptance_status"] == "accepted"
    assert json.loads(show.stdout)["detail"]["flow_id"] == "flow-1"
    assert json.loads(watch.stdout)["detail"]["flow_id"] == "flow-1"
    assert [request[1] for request in requests] == [
        "/agent/orchestration/flows/flow-1/plans",
        "/agent/orchestration/flows/flow-1/decisions",
        "/agent/orchestration/flows/flow-1",
        "/agent/orchestration/flows/flow-1",
    ]
    assert all(request[2]["X-Agent-Runid"] == RUN_ID and request[2]["Authorization"] == f"Bearer {TOKEN}" for request in requests)
    assert not (Path(env["HOME"]) / ".bedrock-gateway/tokens.json").exists()


def test_proposed_plan_guides_box_owner_to_laptop_without_requesting_approval(adapter):
    env, requests = adapter
    result = command(env, "flow", "plans", "flow-2", "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["detail"]["acceptance_status"] == "proposed"
    assert "laptop" in payload["next_action"] and "dashboard" in payload["next_action"]
    assert [request[1] for request in requests] == ["/agent/orchestration/flows/flow-2/plans"]


def test_github_status_uses_owner_route_and_reports_immutable_repository_id(adapter):
    env, requests = adapter
    listing = command(env, "github", "status", "--json")
    exact = command(env, "github", "status", "--repo", "example/project", "--json")
    unknown = command(env, "github", "status", "--repo", "other/private", "--json")
    assert listing.returncode == 0, listing.stderr
    assert exact.returncode == 0, exact.stderr
    assert unknown.returncode == 4, unknown.stderr
    assert json.loads(listing.stdout)["detail"]["connections"][0]["repository_details"] == [
        {"full_name": "example/project", "repository_id": 1234},
    ]
    assert json.loads(exact.stdout)["detail"]["repository_id"] == 1234
    assert "laptop" in json.loads(unknown.stdout)["next_action"]
    assert [request[1] for request in requests] == ["/github/status"] * 3
    assert all(request[2]["X-Agent-Runid"] == RUN_ID for request in requests)


def test_host_run_preserves_the_existing_mcp_bridge_without_enabling_mcp_setup(adapter):
    env, requests = adapter
    initialized = subprocess.run(
        ["bash", str(CLI), "mcp"],
        env=env,
        input=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {},
            }
        )
        + "\n",
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert initialized.returncode == 0, initialized.stderr
    assert json.loads(initialized.stdout)["result"]["serverInfo"]["name"] == "adp-tools"
    assert command(env, "mcp", "configure").returncode == 2
    assert requests == []


def test_invalid_binding_does_not_fall_back_to_a_laptop_session(adapter):
    env, requests = adapter
    env["ADP_CREW_TOOLS_URL"] = "https://example.test"
    result = command(env, "product", "list")
    assert result.returncode == 2
    assert "binding" in result.stderr.lower()
    assert requests == []


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_gate_refuses_without_contacting_adapter(adapter, action):
    env, requests = adapter
    result = command(env, "flow", "gate", action, "example", "--yes", "--expect-plan-hash", "a" * 64)
    assert result.returncode == 2
    assert "laptop" in result.stderr.lower() and "dashboard" in result.stderr.lower()
    assert requests == []


def test_direct_flow_helper_also_refuses_gate(adapter):
    env, requests = adapter
    result = subprocess.run(
        ["python3", str(CLI.with_name("adp-flow.py")), "gate", "approve", "example", "--yes", "--expect-plan-hash", "a" * 64],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 2
    assert "laptop" in result.stderr.lower() and "dashboard" in result.stderr.lower()
    assert requests == []


def test_login_refuses_without_writing_a_human_token(adapter):
    env, requests = adapter
    result = command(env, "login")
    assert result.returncode == 2
    assert "laptop" in result.stderr.lower() and "no token" in result.stderr.lower()
    assert requests == []
    assert not (Path(env["HOME"]) / ".bedrock-gateway/tokens.json").exists()
    assert not list(Path(env["HOME"]).rglob("tokens.json"))


def test_flow_create_previews_then_registers_inert_without_approval(adapter):
    env, requests = adapter
    plan = Path(env["HOME"]) / "plan.json"
    plan.write_text(json.dumps({"flow_slug": "example-flow", "org_id": "tenant-a", "nodes": []}))
    result = command(env, "flow", "create", "--file", str(plan), "--json")
    assert result.returncode == 4, (result.stdout, result.stderr)
    payload = json.loads(result.stdout)
    assert payload["status"] == "pending" and payload["detail"]["flow_id"] == "example-flow"
    assert payload["detail"]["accepted"] is False
    assert [request[1] for request in requests] == [
        "/agent/orchestration/flows/drafts/preview",
        "/agent/orchestration/flows/drafts",
    ]
    assert all(request[2]["X-Agent-Runid"] == RUN_ID for request in requests)
    assert all(request[3]["flow_slug"] == "example-flow" for request in requests)


def test_host_flow_create_with_yes_refuses_before_request(adapter):
    env, requests = adapter
    plan = Path(env["HOME"]) / "plan.json"
    plan.write_text(json.dumps({"flow_slug": "example-flow"}))
    result = command(env, "flow", "create", "--file", str(plan), "--yes", "--json")
    assert result.returncode == 2
    assert requests == []


def test_product_show_and_budget_show_use_host_run_reads_and_budget_set_refuses(adapter):
    """#9522: the adp-flow preflight needs the profile and the Project budget on a Dev Box; writes stay refused."""
    env, requests = adapter
    shown = command(env, "product", "show", "--product", "p-1", "--project", "j-1", "--json")
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout[shown.stdout.index("{") :])["detail"]["delivery_home_implied"] is True
    budget = command(env, "product", "budget", "show", "--product", "p-1", "--project", "j-1", "--json")
    assert budget.returncode == 0, budget.stderr
    assert json.loads(budget.stdout[budget.stdout.index("{") :])["detail"]["budget_usd"] is None
    paths = [path.split("?", 1)[0] for _, path, _ in requests]
    assert "/products/p-1/projects/j-1" in paths and "/agent/orchestration/projects/j-1/budget" in paths
    denied = command(env, "product", "budget", "set", "--product", "p-1", "--project", "j-1", "--budget-usd", "10.00", "--reason", "nope")
    assert denied.returncode == 2 and "Dev Box" in (denied.stderr + denied.stdout)
    assert not any(method == "PUT" for method, _, _ in requests)
