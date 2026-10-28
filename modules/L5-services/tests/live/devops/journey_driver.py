"""Exercise installed first-party clients against one owner-authorized Product."""

import hashlib
import json
import os
import re
import stat
import subprocess
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote, urlsplit

from qualification import ROOT

ENTRIES = ("product", "cli", "mcp", "ui")


def private_path(value, *, directory=False, executable=False):
    path = Path(value)
    if (not path.is_absolute() or path.is_symlink() or path.is_relative_to(ROOT)
            or path.resolve().is_relative_to(ROOT)):
        raise ValueError("first-party client needs an owner-controlled private path")
    mode = path.stat().st_mode
    if ((not stat.S_ISDIR(mode) if directory else not stat.S_ISREG(mode))
            or mode & (0o022 if executable else 0o077)):
        raise ValueError("first-party client needs a protected existing path")
    return path


def validate_driver(manifest):
    driver = manifest.get("journey_driver")
    if not isinstance(driver, dict):
        raise ValueError("first-party journeys need private client configuration")
    scope = driver.get("scope", {})
    if (not isinstance(scope, dict) or set(scope) != {"product_id", "project_id", "binding_id"}
            or any(not isinstance(value, str) or not re.fullmatch(r"[\w-]{1,128}", value)
                   for value in scope.values())):
        raise ValueError("first-party journeys need one exact Product/project/binding")
    base = urlsplit(driver.get("gateway_url", ""))
    if (base.scheme != "https" or not base.hostname or base.username or base.password
            or base.query or base.fragment or base.path not in ("", "/")
            or not re.fullmatch(r"[\w.-]+", driver.get("provider_hostname", ""))):
        raise ValueError("first-party clients need a private HTTPS gateway and native host")
    inputs = driver.get("inputs")
    receipts = driver.get("receipts")
    if (not isinstance(inputs, dict) or set(inputs) != set(ENTRIES)
            or not isinstance(receipts, dict) or set(receipts) != set(ENTRIES) - {"ui"}
            or any(not isinstance(receipt, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", receipt)
                   for receipt in receipts.values()) or len(set(receipts.values())) != 3):
        raise ValueError("each first-party operation needs an input and unique reconciliation receipt")
    for entry, body in inputs.items():
        if (not isinstance(body, dict) or body.get("service_id") != "devops"
                or body.get("binding_id") != scope["binding_id"]
                or type(body.get("configuration_revision")) is not int or body["configuration_revision"] < 1
                or body.get("capability") not in {"investigation", "release_readiness", "release_verification"}
                or not isinstance(body.get("devops_input"), dict)
                or body["devops_input"].get("kind") != body["capability"]):
            raise ValueError("first-party operation input must use one selected DevOps binding and capability")
    for name in ("api_token_env", "mcp_token_env"):
        key = driver.get(name, "")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]+", key) or not os.environ.get(key):
            raise ValueError("first-party operations need distinct private credentials")
    selected = {os.environ[channel["token_env"]] for channel in manifest["readback_channels"].values()}
    selected.update((os.environ[driver["api_token_env"]], os.environ[driver["mcp_token_env"]]))
    if len(selected) != 6:
        raise ValueError("first-party action and independent readback credentials must differ")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", driver.get("cli_deployment", "")):
        raise ValueError("installed CLI needs an explicitly selected deployment")
    cli = private_path(driver.get("cli_executable"), executable=True)
    if not os.access(cli, os.X_OK) or hashlib.sha256(cli.read_bytes()).hexdigest() != driver.get("cli_sha256"):
        raise ValueError("installed CLI differs from the reviewed private pin")
    private_path(driver.get("cli_home"), directory=True)
    private_path(driver.get("browser_storage_state"))
    if manifest["ingress_policy"]["launch_path"] != (
            f"/api/v1/products/{scope['product_id']}/projects/{scope['project_id']}"
            f"/services/devops/bindings/{scope['binding_id']}/browser-launch"):
        raise ValueError("browser launch must match independently reviewed ingress")
    return driver


class FirstPartyDriver:
    def __init__(self, manifest, directory, *, deadline, max_requests):
        import httpx
        self.manifest = manifest
        self.driver = manifest["journey_driver"]
        self.directory = directory
        self.deadline = deadline
        self.max_requests = max_requests
        self.calls = 0
        self.client = httpx.Client(follow_redirects=False, timeout=15)
        scope = self.driver["scope"]
        self.path = (f"/api/v1/products/{quote(scope['product_id'], safe='')}/projects/"
                     f"{quote(scope['project_id'], safe='')}/services/devops")

    def close(self):
        self.client.close()

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("first-party journey exceeded authorized deadline")
        return remaining

    def journal(self, entry, status, receipt, run_id=None):
        path = self.directory / f"devops-{self.manifest['authorization']['run_id']}-journey-actions.jsonl"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as sink:
            sink.write(json.dumps({"entry_point": entry, "status": status, "receipt": receipt,
                                   "run_id": run_id}, sort_keys=True) + "\n")
            sink.flush()
            os.fsync(sink.fileno())

    def request(self, method, path, *, token_env, body=None, receipt=None):
        self.calls += 1
        if self.calls > self.max_requests:
            raise ValueError("first-party request bound exceeded")
        response = self.client.request(method, self.driver["gateway_url"].rstrip("/") + path,
                                       json=body, headers={
                                           "Authorization": "Bearer " + os.environ[self.driver[token_env]],
                                           **({"Idempotency-Key": receipt} if receipt else {})},
                                       timeout=min(self.remaining(), 15))
        if response.status_code not in ({200, 202} if method == "POST" else {200}) or len(response.content) > 65536:
            raise ValueError("first-party API denied or returned an oversized response")
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("first-party API did not return a run")
        return result

    def run_product(self):
        return self.request("POST", self.path + "/runs", token_env="api_token_env",
                            body=self.driver["inputs"]["product"], receipt=self.driver["receipts"]["product"])

    def cli_environment(self):
        environment = {key: value for key, value in os.environ.items()
                       if key not in {"ADP_HOME", "ADP_DEPLOYMENT", "ADP_GATEWAY_URL", "BG_CONFIG_DIR"}
                       and not key.startswith("ADP_DEPLOYMENT_")}
        environment["HOME"] = self.driver["cli_home"]
        environment["ADP_HOME"] = str(Path(self.driver["cli_home"]) / ".adp")
        return environment

    def cli_command(self, *args):
        return [self.driver["cli_executable"], "--deployment", self.driver["cli_deployment"], *args]

    def check_cli_target(self):
        result = subprocess.run(self.cli_command("deployment", "resolve", "--format", "json"),
                                capture_output=True, timeout=min(self.remaining(), 20), env=self.cli_environment())
        if result.returncode or len(result.stdout) > 65536:
            raise ValueError("installed CLI deployment cannot be independently resolved")
        metadata = json.loads(result.stdout)
        if (not isinstance(metadata, dict) or metadata.get("deployment") != self.driver["cli_deployment"]
                or metadata.get("gateway_url", "").rstrip("/") != self.driver["gateway_url"].rstrip("/") + "/api"):
            raise ValueError("installed CLI is connected to a different gateway")

    def run_cli(self):
        input_path = self.directory / f"devops-{self.manifest['authorization']['run_id']}-cli-input.json"
        descriptor = os.open(input_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as destination:
            json.dump(self.driver["inputs"]["cli"], destination)
            destination.flush()
            os.fsync(destination.fileno())
        scope = self.driver["scope"]
        command = self.cli_command("service", "run", "--service", "devops",
                   "--product", scope["product_id"], "--project", scope["project_id"],
                   "--input", str(input_path), "--idempotency-key", self.driver["receipts"]["cli"], "--json")
        result = subprocess.run(command, capture_output=True, timeout=min(self.remaining(), 30),
                                env=self.cli_environment())
        if result.returncode or len(result.stdout) > 65536:
            raise ValueError("installed CLI submission failed or is uncertain; reconcile receipt privately")
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict) or payload.get("status") not in {"ok", "accepted"}:
            raise ValueError("installed CLI did not acknowledge native submission")
        return payload.get("detail")

    def run_mcp(self):
        response = self.request("POST", "/api/v1/l5/mcp/tools/call", token_env="mcp_token_env",
                                body={"tool": "l5___submit_run", "arguments": {
                                    "product_id": self.driver["scope"]["product_id"],
                                    "project_id": self.driver["scope"]["project_id"], "service_id": "devops",
                                    "input": self.driver["inputs"]["mcp"],
                                    "idempotency_key": self.driver["receipts"]["mcp"]}})
        if response.get("isError") or response.get("structuredContent", {}).get("http_status") != 202:
            raise ValueError("MCP tool did not acknowledge native submission")
        return response["structuredContent"].get("data")

    def run_ui(self):
        command = ["node", str(Path(__file__).with_name("browser.mjs"))]
        payload = {"url": self.driver["gateway_url"], "scope": self.driver["scope"],
                   "storage_state": self.driver["browser_storage_state"],
                   "input": self.driver["inputs"]["ui"], "provider_hostname": self.driver["provider_hostname"],
                   "journal": str(self.directory / f"devops-{self.manifest['authorization']['run_id']}-journey-actions.jsonl")}
        result = subprocess.run(command, input=json.dumps(payload).encode(), capture_output=True,
                                timeout=min(self.remaining(), 45), cwd=ROOT / "modules/gateway/frontend")
        if result.returncode or len(result.stdout) > 65536:
            raise ValueError("first-party browser run or native handoff failed; reconcile private journal")
        return json.loads(result.stdout)

    def read_native(self, run_id):
        for attempt in range(self.max_requests - self.calls):
            observed = self.request("GET", self.path + "/runs/" + quote(run_id, safe=""), token_env="api_token_env")
            if observed.get("run_id") != run_id or observed.get("scope", {}).get("product_id") != self.driver["scope"]["product_id"] or observed.get("scope", {}).get("project_id") != self.driver["scope"]["project_id"]:
                raise ValueError("first-party native run belongs to a different scope")
            if observed.get("state") == "succeeded":
                native = observed.get("native_job_ref", {})
                native_id = native.get("job_id") or native.get("record_id") if isinstance(native, dict) else None
                if not native_id:
                    raise ValueError("first-party run did not produce a native job")
                return native_id
            if observed.get("state") in {"failed", "blocked", "partial", "cancelled", "expired"}:
                raise ValueError("first-party native run did not complete")
            time.sleep(min(self.remaining(), 2))
        raise ValueError("first-party native polling exceeded request bound")


def drive_journeys(manifest, directory, *, deadline, driver_factory=FirstPartyDriver):
    config = validate_driver(manifest)
    budget = sum(manifest["limits"][config["inputs"][entry]["capability"]]["max_requests"] for entry in ENTRIES)
    journal = directory / f"devops-{manifest['authorization']['run_id']}-journey-actions.jsonl"
    descriptor = os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.close(descriptor)
    target = driver_factory(manifest, directory, deadline=deadline, max_requests=budget)
    results = {}
    try:
        target.check_cli_target()
        for entry in ENTRIES:
            receipt = config["receipts"].get(entry)
            target.journal(entry, "prepared", receipt)
            try:
                response = getattr(target, f"run_{entry}")()
                if entry == "ui":
                    if not isinstance(response, dict) or response.get("native_handoff") is not True:
                        raise ValueError("first-party browser did not reach the native UI")
                    receipt = response.get("receipt")
                    if not isinstance(receipt, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", receipt):
                        raise ValueError("first-party UI lacks a reconciliable run receipt")
                run_id = response.get("run_id") if isinstance(response, dict) else None
                if not isinstance(run_id, str) or not re.fullmatch(r"[\w-]{1,128}", run_id) or run_id in {value["run_id"] for value in results.values()}:
                    raise ValueError("first-party submission lacks a unique native run")
                target.journal(entry, "acknowledged", receipt, run_id)
                native_id = target.read_native(run_id)
                if not isinstance(native_id, str) or not native_id:
                    raise ValueError("first-party native result was not independently read back")
                results[entry] = {"run_id": run_id, "native_id": native_id}
                target.journal(entry, "verified", receipt, run_id)
            except Exception:
                target.journal(entry, "uncertain", receipt)
                raise
        return results
    finally:
        target.close()


def verify_driven_journeys(manifest, observed, driven):
    if (not isinstance(observed, list) or not isinstance(driven, dict)
            or {item.get("entry_point") for item in observed if isinstance(item, dict)} != set(ENTRIES)
            or set(driven) != set(ENTRIES)):
        raise ValueError("four first-party journeys need independent native readbacks")
    spend = {}
    for item in observed:
        entry = item["entry_point"]
        if (item.get("run_id") != driven[entry]["run_id"]
                or item.get("native_id") != driven[entry]["native_id"]
                or item.get("scope") != manifest["journey_driver"]["scope"]):
            raise ValueError("first-party journey observation differs from native operation")
        usage = item.get("usage", {})
        capability = manifest["journey_driver"]["inputs"][entry]["capability"]
        limit = manifest["limits"][capability]
        try:
            amount = Decimal(str(usage["spend_usd"]))
        except (TypeError, ValueError, KeyError, InvalidOperation):
            raise ValueError("first-party operation lacks measured native spend") from None
        if (not amount.is_finite() or amount < 0 or type(usage.get("requests")) is not int
                or usage["requests"] < 1 or type(usage.get("elapsed_seconds")) is not int
                or not 0 <= usage["elapsed_seconds"] <= limit["deadline_seconds"]):
            raise ValueError("first-party operation lacks bounded native usage")
        previous = spend.get(capability, (Decimal(0), 0))
        spend[capability] = (previous[0] + amount, previous[1] + usage["requests"])
    if any(amount > Decimal(str(manifest["limits"][capability]["max_spend_usd"]))
           or requests > manifest["limits"][capability]["max_requests"]
           for capability, (amount, requests) in spend.items()):
        raise ValueError("first-party native operations exceeded shared capability budget")
