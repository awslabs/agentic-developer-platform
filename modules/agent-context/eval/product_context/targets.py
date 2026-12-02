"""Real client and read-only worker observers for owned Context fixtures.

No fabricated JWTs, caller identity headers, Console access or shared mutations.
Configuration, journals, tokens and raw observations must remain private.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen
from uuid import uuid4

from oracles import digest


class Unavailable(RuntimeError):
    pass


def write_private(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream, indent=2)


def run(command, *, env=None, payload=None, timeout=150):
    proc = subprocess.run(command, input=payload, env=env, capture_output=True,
                          text=True, timeout=timeout)
    return proc.returncode, proc.stdout


def unpack(value):
    """Unwrap the actual MCP facade/JSON-RPC/content envelopes."""
    for _ in range(10):
        if isinstance(value, str):
            value = json.loads(value)
        elif isinstance(value, dict) and "results" in value:
            return value
        elif isinstance(value, dict) and "result" in value:
            value = value["result"]
        elif isinstance(value, dict) and "content" in value:
            value = value["content"][0]["text"]
        else:
            return value
    raise Unavailable("mcp_envelope_depth")


class Target:
    def __init__(self, config_path: Path, directory: Path):
        if config_path.stat().st_mode & 0o077:
            raise Unavailable("target_config_must_be_private")
        self.config = json.loads(config_path.read_text())
        self.directory = directory
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.base = self.config["base_url"].rstrip("/")
        if not self.base.startswith("https://"):
            raise Unavailable("https_target_required")
        self.journal_path = directory / "fixtures.json"
        fresh = not self.journal_path.exists()
        self.journal = ({"run_id": str(uuid4()), "products": {}}
                        if fresh
                        else json.loads(self.journal_path.read_text()))
        self.sessions = {}
        self.environments = {}
        self.operation_path = directory / "operations.json"
        if fresh:
            write_private(self.operation_path, [])
        self.operations = self.read_operations()
        self.save()

    def read_operations(self):
        try:
            recorded = json.loads(self.operation_path.read_text())
            if not isinstance(recorded, list) or any(
                not isinstance(row, list) or len(row) != 2 or
                any(not isinstance(value, str) or not value for value in row)
                for row in recorded
            ):
                raise Unavailable("invalid_execution_journal")
            return recorded
        except (OSError, ValueError) as exc:
            raise Unavailable("invalid_execution_journal") from exc

    def save(self):
        write_private(self.journal_path, self.journal)

    def read_owned_chats(self):
        try:
            recorded = json.loads(self.journal_path.read_text())
            ownership = {"owned_chat_sessions", "chat_sidecars"}
            original = {key: value for key, value in self.journal.items() if key not in ownership}
            current = {key: value for key, value in recorded.items() if key not in ownership}
            sessions = recorded.get("owned_chat_sessions", [])
            previous = self.journal.get("owned_chat_sessions", [])
            sidecars = recorded.get("chat_sidecars", [])
            previous_sidecars = self.journal.get("chat_sidecars", [])
            if (not isinstance(recorded, dict) or current != original
                    or not isinstance(sessions, list) or not isinstance(previous, list)
                    or sessions[:len(previous)] != previous
                    or not isinstance(sidecars, list) or not isinstance(previous_sidecars, list)
                    or sidecars[:len(previous_sidecars)] != previous_sidecars
                    or len(sidecars) != len(set(sidecars))
                    or any(not isinstance(name, str)
                           or not re.fullmatch(r"chat-sessions-[a-f0-9]{32}\.json", name)
                           for name in sidecars)
                    or any(not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", session)
                           for session in sessions)):
                raise Unavailable("invalid_fixture_journal")
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            raise Unavailable("invalid_fixture_journal") from exc
        self.journal = recorded

    def read_chat_sidecars(self):
        self.read_owned_chats()
        names = self.journal.get("chat_sidecars", [])
        if (not isinstance(names, list) or any(not isinstance(name, str) for name in names)
                or len(names) != len(set(names))):
            raise Unavailable("invalid_chat_session_journal")
        if {path.name for path in self.directory.glob("chat-sessions-*.json")} != set(names):
            raise Unavailable("invalid_chat_session_journal")
        scopes = {(owned["response"]["product_id"], owned["response"]["project_id"])
                  for owned in self.journal["products"].values() if "response" in owned}
        recorded = []
        try:
            for name in names:
                if not isinstance(name, str) or not re.fullmatch(r"chat-sessions-[a-f0-9]{32}\.json", name):
                    raise Unavailable("invalid_chat_session_journal")
                sidecar = json.loads((self.directory / name).read_text())
                sessions = sidecar["sessions"]
                if (set(sidecar) != {"run_id", "product_id", "project_id", "sessions", "complete"}
                        or sidecar["run_id"] != self.journal["run_id"]
                        or (sidecar["product_id"], sidecar["project_id"]) not in scopes
                        or not isinstance(sidecar["complete"], bool)
                        or not isinstance(sessions, list)
                        or any(not isinstance(session, str)
                               or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", session)
                               for session in sessions)):
                    raise Unavailable("invalid_chat_session_journal")
                recorded.append((name, sidecar))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Unavailable("invalid_chat_session_journal") from exc
        owned = self.journal.setdefault("owned_chat_sessions", [])
        for _name, sidecar in recorded:
            for session in sidecar["sessions"]:
                if session not in owned:
                    owned.append(session)
        self.save()
        return recorded

    def api(self, method, path, body=None, *, actor="owner", headers=None):
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        if actor:
            req_headers["Authorization"] = "Bearer " + self.sessions[actor]["access_token"]
        data = json.dumps(body).encode() if body is not None else None
        request = Request(self.base + "/api" + path, data=data, headers=req_headers, method=method)
        try:
            with urlopen(request, timeout=40) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except HTTPError as exc:
            # No arbitrary response body in exceptions/logs.
            return exc.code, None

    def login(self, actor):
        credential = {key: self.config["credentials"][actor][key] for key in ("username", "password")}
        status, tokens = self.api("POST", "/auth/cli/password", credential, actor=None)
        if status != 200 or not tokens:
            raise Unavailable("ordinary_login_failed")
        claims = json.loads(base64.urlsafe_b64decode(tokens["access_token"].split(".")[1] + "=="))
        tokens["expires_at"] = claims["exp"]
        self.sessions[actor] = tokens
        status, identity = self.api("GET", "/auth/me", actor=actor)
        if status != 200:
            raise Unavailable("identity_readback_failed")
        write_private(self.directory / (actor + "-session.json"), tokens)
        return identity

    def prior_identity(self, prior):
        binding = prior.get("actor", {})
        token_path = Path(binding.get("token_file", ""))
        if not token_path.is_absolute():
            raise Unavailable("prior_token_file_required")
        try:
            descriptor = os.open(token_path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor) as stream:
                mode = os.fstat(stream.fileno()).st_mode
                if not stat.S_ISREG(mode) or mode & 0o077:
                    raise Unavailable("prior_token_must_be_private")
                token = stream.read(8193).strip()
        except OSError as exc:
            raise Unavailable("prior_token_unavailable") from exc
        expected = {key: binding.get(key) for key in ("user_id", "org_id", "is_admin")}
        if not token or len(token) > 8192 or not all(
            isinstance(expected[key], str) and expected[key] for key in ("user_id", "org_id")
        ) or type(expected["is_admin"]) is not bool:
            raise Unavailable("prior_actor_binding_missing")
        if expected["user_id"] in {
            self.config["expected_identities"][actor]["user_id"] for actor in ("owner", "nonmember")
        }:
            raise Unavailable("prior_actor_must_be_separate")
        self.sessions["prior_l5"] = {"access_token": token}
        try:
            status, identity = self.api("GET", "/auth/me", actor="prior_l5")
            if (status != 200 or not isinstance(identity, dict)
                    or any(identity.get(key) != value for key, value in expected.items())
                    or identity.get("account_type") != "human"):
                raise Unavailable("prior_actor_identity_mismatch")
        except Exception:
            self.sessions.pop("prior_l5", None)
            raise
        return identity

    def prior_artifact(self, task_id, artifact_id):
        path = "/v1/tasks/" + quote(task_id, safe="") + "/artifacts/" + quote(artifact_id, safe="")
        request = Request(self.base + "/api" + path, headers={
            "Authorization": "Bearer " + self.sessions["prior_l5"]["access_token"]}, method="GET")
        try:
            with urlopen(request, timeout=40) as response:
                return response.status, response.read(65537), response.headers.get("X-Adp-Content-Sha256")
        except HTTPError as exc:
            return exc.code, None, None

    def clients(self, actor):
        # Isolate the legacy auth store as well as the deployment registry.
        # ADP_HOME alone still adopts the operator's same-gateway login.
        client_root = (self.directory / ("cli-" + actor)).resolve()
        if not client_root.is_relative_to(self.directory.resolve()):
            raise Unavailable("cli_storage_outside_qualification")
        legacy_root = client_root / "legacy-auth"
        if not legacy_root.resolve().is_relative_to(client_root):
            raise Unavailable("cli_storage_outside_qualification")
        client_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("ADP_", "BG_", "SIGV4_"))}
        env.update(ADP_HOME=str(client_root), ADP_DEPLOYMENT="qualification",
                   ADP_LEGACY_CONFIG_DIR=str(legacy_root))
        cli = Path(self.config["cli"])
        status, _ = run(["bash", str(cli), "deployment", "add", "qualification", "--url", self.base, "--json"], env=env)
        if status:
            raise Unavailable("cli_deployment_setup")
        code = ("import sys,json;sys.path.insert(0,sys.argv[1]);"
                "from adp_deployments import resolve;print(json.dumps(resolve().environment()))")
        status, output = run([sys.executable, "-c", code, str(cli.parent)], env=env)
        if status:
            raise Unavailable("cli_deployment_resolution")
        env.update(json.loads(output))
        root = Path(env["BG_CONFIG_DIR"])
        # Refuse resolver regressions and pre-existing symlinks before writing
        # either credentials or config, or handing paths to a client process.
        paths = [root / "tokens.json", root / "config.json"]
        paths.extend(Path(env[key]) for key in (
            "ADP_LEGACY_CONFIG_DIR", "ADP_STATE_DIR", "ADP_RUNTIME_DIR", "ADP_LOG_DIR"))
        if any(not path.is_absolute() or not path.resolve().is_relative_to(client_root)
               for path in paths):
            raise Unavailable("cli_storage_outside_qualification")
        session = self.sessions[actor]
        write_private(root / "tokens.json", session)
        write_private(root / "config.json", {"gateway_url": self.base, **{
            key: session[key] for key in ("region", "client_id", "user_pool_id")}})
        self.environments[actor] = env

    def setup(self, sources):
        pins = {name: {key: source[key] for key in ("url", "sha256", "revision")}
                for name, source in sources.items()}
        if self.journal.get("source_pins", pins) != pins:
            raise Unavailable("fixture_source_pins_changed")
        self.journal["source_pins"] = pins
        self.save()
        for name, source in sources.items():
            owned = self.journal["products"].setdefault(name, {})
            if owned.get("cleaned"):
                raise Unavailable("fresh_namespace_required")
            if "response" not in owned:
                body = {"name": f"Context 8149 evaluator {self.journal['run_id'][:8]} {name}",
                        "purpose": "Owned temporary Product Context evaluator qualification fixture.",
                        "intended_users": ["Context evaluators"], "starting_point": "idea",
                        "project": {"mode": "create"}}
                owned["create_request"] = body
                self.save()
                status, response = self.api("POST", "/v1/products", body, headers={
                    "Idempotency-Key": f"context-8149-{self.journal['run_id']}-{name}"})
                if status not in (200, 201):
                    raise Unavailable("owned_product_creation_failed")
                owned["response"] = response
                self.save()
            with urlopen(source["url"], timeout=30) as response:
                raw = response.read(65537)
            if digest(raw) != source["sha256"] or len(raw) > 65536:
                raise Unavailable("independent_source_digest_mismatch")
            (self.directory / (name + "-source.md")).write_bytes(raw)
            if "asset" not in owned:
                status, asset = self.api("POST", "/agent-context/assets", {
                    "asset_type": "url", "source_ref": source["url"],
                    "display_name": "Context evaluator " + name,
                    "scope": "product", "product_id": owned["response"]["product_id"],
                    "tags": {"qualification": "context-8149", "run_id": self.journal["run_id"]},
                })
                if status != 201:
                    raise Unavailable("owned_asset_registration_failed")
                owned["asset"] = asset
                self.save()

    def wait_indexed(self, name):
        fixture = self.journal["products"][name]
        deadline = time.monotonic() + self.config.get("ingestion_timeout_seconds", 300)
        while True:
            status, body = self.api("GET", "/agent-context/assets/" + fixture["asset"]["id"] + "/status")
            if status != 200:
                raise Unavailable("asset_status_unavailable")
            write_private(self.directory / (name + "-status.json"), body)
            if body["status"] in ("complete", "failed", "partial", "access_revoked"):
                return body
            if time.monotonic() >= deadline:
                raise Unavailable("ingestion_deadline")
            time.sleep(5)

    def search(self, name, query, *, actor="owner"):
        return self.api("POST", "/agent-context/assets/search", {
            "scope": "product", "product_id": self.journal["products"][name]["response"]["product_id"],
            "query": query, "limit": 20}, actor=actor)

    def cli_show(self, name, *, actor="owner"):
        rc, output = run(["bash", self.config["cli"], "knowledge", "show",
                          self.journal["products"][name]["asset"]["id"], "--json"],
                         env=self.environments[actor])
        return rc, json.loads(output)

    def mcp(self, tool, arguments, *, actor="owner"):
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": tool, "arguments": arguments}}
        rc, output = run([sys.executable, str(Path(self.config["cli"]).with_name("adp-mcp.py"))],
                         payload=json.dumps(message) + "\n", env=self.environments[actor])
        if rc:
            raise Unavailable("mcp_process_failed")
        wrapper = json.loads(output)["result"]
        receipt = json.loads(wrapper["content"][0]["text"])
        if receipt.get("execution_id") and tool == "knowledge___search":
            self.operations.append((actor, receipt["operation_ref"]))
            write_private(self.directory / "operations.json", self.operations)
        write_private(self.directory / ("mcp-" + str(uuid4()) + ".json"), wrapper)
        return wrapper, receipt

    def browser(self, name, query):
        owned = self.journal["products"][name]
        data = {"base_url": self.base, "tokens": self.sessions["owner"], "query": query,
                "product_id": owned["response"]["product_id"],
                "project_id": owned["response"]["project_id"],
                "display_name": owned["asset"]["display_name"],
                "playwright_module": self.config["playwright_module"]}
        rc, output = run(["node", str(Path(__file__).with_name("browser.cjs"))],
                         payload=json.dumps(data), timeout=90)
        if rc:
            write_private(self.directory / "browser-failure.json", json.loads(output) if output else {})
            raise Unavailable("served_ui_observation_failed")
        return json.loads(output)

    def chat(self, name, query, fact):
        owned = self.journal["products"][name]
        sidecar = "chat-sessions-" + uuid4().hex + ".json"
        self.read_owned_chats()
        self.journal.setdefault("chat_sidecars", []).append(sidecar)
        self.save()
        write_private(self.directory / sidecar,
                      {"run_id": self.journal["run_id"],
                       "product_id": owned["response"]["product_id"],
                       "project_id": owned["response"]["project_id"],
                       "sessions": [], "complete": False})
        data = {"mode": "chat", "base_url": self.base, "tokens": self.sessions["owner"],
                "query": query, "product_id": owned["response"]["product_id"],
                "project_id": owned["response"]["project_id"],
                "fact": fact,
                "playwright_module": self.config["playwright_module"],
                "run_id": self.journal["run_id"], "session_journal": str(self.directory / sidecar)}
        try:
            rc, output = run(["node", str(Path(__file__).with_name("browser.cjs"))],
                             payload=json.dumps(data), timeout=150)
            observation = json.loads(output) if output else {}
        except (subprocess.TimeoutExpired, ValueError):
            rc, observation = 1, {}
        finally:
            self.read_chat_sidecars()
        session_id = observation.get("session_id") if isinstance(observation, dict) else None
        if (rc or session_id not in self.journal.get("owned_chat_sessions", [])
                or not json.loads((self.directory / sidecar).read_text())["complete"]):
            write_private(self.directory / (name + "-chat-failure.json"),
                          {"error": "chat_observation_failed", "stage": observation.get("stage")
                           if isinstance(observation, dict) else None})
            raise Unavailable("served_chat_observation_failed")
        return session_id

    def worker(self, status):
        names = sorted({s.get("worker_pod") for s in status.get("stages", []) if s.get("worker_pod")})
        if not names:
            raise Unavailable("worker_not_observed")
        observations = []
        for name in names:
            rc, out = run(["kubectl", "--kubeconfig", self.config["kubeconfig"], "-n",
                           self.config["namespace"], "get", "pod", name, "-o", "json"], timeout=30)
            if rc:
                raise Unavailable("worker_readback_unavailable")
            pod = json.loads(out)
            observations.append({"pod": name, "uid": pod["metadata"]["uid"],
                                 "service_account": pod["spec"].get("serviceAccountName"),
                                 "images": [x.get("imageID", "") for x in pod["status"].get("containerStatuses", [])]})
        return observations

    def close_owned_chats(self):
        assertions = {}
        scopes = {("owner", owned["response"]["product_id"], owned["response"]["project_id"])
                  for owned in self.journal["products"].values() if "response" in owned}
        for session_id in self.journal.get("owned_chat_sessions", []):
            key = "chat_session:" + session_id
            assertions[key] = False
            if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", session_id):
                continue
            try:
                status, scope = self.api("GET", f"/chat/sessions/{session_id}/project")
                if status != 200 or not isinstance(scope, dict) or (
                    "owner", scope.get("product_id"), scope.get("project_id")) not in scopes:
                    continue
                ended, _ = self.api("POST", f"/chat/sessions/{session_id}/end")
                if ended != 200:
                    continue
                for _ in range(30):
                    read, mode = self.api("GET", f"/chat/sessions/{session_id}/mode")
                    if read == 200 and isinstance(mode, dict) and mode.get("mode") == "persistent" \
                            and mode.get("health") == "ended":
                        assertions[key] = True
                        break
                    time.sleep(2)
            except Exception:
                pass
        return assertions

    def cleanup(self):
        sidecars = self.read_chat_sidecars()
        assertions = {"chat_observation:" + name: bool(sidecar["complete"] and sidecar["sessions"])
                      for name, sidecar in sidecars}
        assertions.update(self.close_owned_chats())
        operations = list(self.operations)
        try:
            recorded = self.read_operations()
            if any(actor not in self.sessions for actor, _reference in recorded):
                raise Unavailable("invalid_execution_journal")
            operations.extend(recorded)
        except Unavailable:
            assertions["execution_journal_valid"] = False
        for actor, reference in dict.fromkeys(tuple(row) for row in operations):
            try:
                _, receipt = self.mcp("adp___execution_close", {"operation_ref": reference}, actor=actor)
                assertions["execution:" + reference] = (receipt.get("state") == "closed"
                                                         and receipt.get("cleanup_status") == "confirmed")
            except Exception:
                assertions["execution:" + reference] = False
        for name, owned in self.journal["products"].items():
            if "response" not in owned:
                assertions[name + ":unresolved_creation"] = False
                continue
            try:
                if "asset" in owned:
                    asset = owned["asset"]["id"]
                    status, _ = self.api("DELETE", "/agent-context/assets/" + asset)
                    read, _ = self.api("GET", "/agent-context/assets/" + asset)
                    search, payload = self.search(name, "Python")
                    assertions[name + ":asset_removed"] = status in (200, 204, 404) and read == 404
                    assertions[name + ":search_invalidated"] = search == 200 and payload.get("items") == []
                profile = owned["response"]
                path = f"/v1/products/{profile['product_id']}/projects/{profile['project_id']}"
                status, current = self.api("GET", path)
                if status != 200:
                    raise Unavailable("cleanup_product_readback")
                if not current.get("archived_at"):
                    status, _ = self.api("POST", path + "/lifecycle", {
                        "action": "archive", "reason": "Owned Context evaluation cleanup"}, headers={
                            "If-Profile-Revision": str(current["revision"]),
                            "Idempotency-Key": f"context-8149-cleanup-{self.journal['run_id']}-{name}"})
                check, archived = self.api("GET", path)
                assertions[name + ":product_archived"] = (status in (200, 201) and check == 200
                                                           and bool(archived.get("archived_at")))
                owned["cleaned"] = all(v for k, v in assertions.items() if k.startswith(name + ":"))
                self.save()
            except Exception:
                assertions[name + ":cleanup_completed"] = False
        if not operations and not self.journal["products"]:
            assertions["empty_owned_set"] = True
        outcome = {"status": "passed" if all(assertions.values()) else "failed", "assertions": assertions,
                   "boundary": "Owned assets soft-removed, owned Products archived; physical retention unchanged."}
        self.journal.setdefault("cleanup_attempts", []).append(outcome)
        self.save()
        return outcome
