"""Protected fault and readback transport; no local service or worker provisioned."""

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from assessment_live import LiveAssessmentDriver
from clients import api_reader
from clients_setup import LiveSetupDriver
from evidence import AttemptJournal


ROOT = Path(__file__).resolve().parents[4]


def validate_recovery_fixture(case, foreign_case):
    selection = case.get("recovery")
    if not isinstance(selection, dict) or selection.get("authorized_faults") is not True:
        raise ValueError("private owner authorization for worker faults required")
    path = Path(selection["journal_file"])
    snapshot = Path(str(path) + ".fault.json")
    if (not path.is_absolute() or path.is_relative_to(ROOT) or path.exists() or snapshot.exists() or snapshot.is_symlink()
            or not path.parent.is_dir() or path.parent.stat().st_mode & 0o077):
        raise ValueError("recovery attempts require a fresh private journal outside the checkout")
    for field in ("fault_url", "worker_read_url", "publication_read_url", "cleanup_url", "native_read_url"):
        url = urlsplit(selection[field])
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment):
            raise ValueError("owner-supplied fault and evidence endpoints must be HTTPS origins")
    for field in ("fault_token_env", "worker_token_env", "publication_token_env", "cleanup_token_env",
                  "native_token_env", "revoked_token_env"):
        if not os.environ.get(selection[field]):
            raise ValueError("missing independently authorized fault, denial or evidence credential")
    if (len({os.environ[selection[field]] for field in ("fault_token_env", "worker_token_env",
            "publication_token_env", "cleanup_token_env", "native_token_env")}) != 5
            or foreign_case["scope"]["tenant_id"] == case["scope"]["tenant_id"]
            or selection.get("exclusive_agent_space") is not True
            or selection.get("exclusive_worker_pool") is not True):
        raise ValueError("fault injection, readback and foreign tenant require separate authorities")
    if (selection["max_attempts"] < 1 or selection["max_attempts"] > case["max_attempts"]
            or not selection["receipt"] or not selection["foreign_product_id"]
            or selection["foreign_product_id"] == case["scope"]["product_id"]):
        raise ValueError("missing attempt bound, receipt or denied Product counterexample")


class LiveRecoveryDriver:
    def __init__(self, case, foreign_case):
        validate_recovery_fixture(case, foreign_case)
        self.case, self.foreign_case = case, foreign_case
        self.deadline = time.monotonic() + case["deadline_seconds"]
        self.api = httpx.Client(base_url=case["api_url"], timeout=20, follow_redirects=False,
                                headers={"Authorization": "Bearer " + os.environ[case["api_token_env"]]})
        self.read_api = api_reader(self.api)
        self.journal = AttemptJournal(case["recovery"]["journal_file"])
        self.run_id = None
        self.setup = object.__new__(LiveSetupDriver)
        self.setup.case, self.setup.deadline = case, self.deadline
        self.setup.mcp = httpx.Client(base_url=case["api_url"], timeout=20, follow_redirects=False,
                                     headers={"Authorization": "Bearer " + os.environ[case["mcp_token_env"]]})
        self.setup.journal = self.journal
        self.native = object.__new__(LiveAssessmentDriver)
        self.native.case, self.native.deadline = case, self.deadline
        self.native.api, self.native.read_api, self.native.setup = self.api, self.read_api, self.setup

    def close(self):
        self.api.close()
        self.setup.mcp.close()

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise AssertionError("recovery exceeded the authorized deadline; retain private evidence")
        return left

    def _request(self, method, url, token_env, *, body=None):
        self.remaining()
        with httpx.Client(timeout=min(20, self.remaining()), follow_redirects=False) as client:
            response = client.request(method, url, json=body,
                                      headers={"Authorization": "Bearer " + os.environ[token_env]})
        response.raise_for_status()
        return response.json()

    def _journal_effect(self, operation, status, work_id, effect_id=None):
        self.journal.append({"attempt_id": operation, "operation": operation, "status": status,
                             "run_id": self.run_id, "work_id": work_id, "effect_id": effect_id,
                             "observed_at": datetime.now(UTC).isoformat()})

    def check_selection(self, selection):
        scope = self.case["scope"]
        path = (f"/v1/products/{quote(scope['product_id'], safe='')}/projects/"
                f"{quote(scope['project_id'], safe='')}/services/security")
        config = self.read_api(path + "/configuration")
        binding = self.read_api(path + "/bindings/" + quote(selection["binding_id"], safe=""))
        if (config["scope"] != scope or binding["scope"] != scope
                or config["configuration_id"] != self.case["selected"]["configuration_id"]
                or config["revision"] != selection["input"]["configuration_revision"]
                or binding["binding_id"] != selection["binding_id"]
                or binding["configuration_id"] != config["configuration_id"]
                or binding["state"] != "ready"
                or binding["provider_identity"] != self.case["selected"]["provider_identity"]):
            raise AssertionError("fault target differs from independently read selected configuration or binding")
        self.setup.verify_provider_authority(self.case["provider"])

    def arm_faults(self, selection):
        self._journal_effect("fault_arm", "prepared", selection["receipt"])
        response = self._request("POST", selection["fault_url"], selection["fault_token_env"], body={
            "action": "arm", "receipt": selection["receipt"],
            "faults": ["uncertain_submit_ack", "publication_ack"]})
        if (response.get("receipt") != selection["receipt"] or response.get("armed") is not True
                or response.get("scope") != self.case["scope"]):
            raise AssertionError("authorized fault boundaries were not armed")
        self._journal_effect("fault_arm", "acknowledged", selection["receipt"])

    def submit(self, selection):
        self.check_selection(selection)
        self._journal_effect("run_submit", "prepared", selection["receipt"])
        try:
            response = self.setup.mcp_call("l5___submit_run", {**self.setup._scope(),
                                           "input": selection["input"],
                                           "idempotency_key": selection["receipt"]}, status=202)
        except (httpx.TimeoutException, httpx.TransportError):
            return
        self.run_id = response["run_id"]
        self._journal_effect("run_submit", "acknowledged", selection["receipt"], self.run_id)

    def _worker(self, selection):
        packet = self._request("GET", selection["worker_read_url"], selection["worker_token_env"])
        if packet.get("receipt") != selection["receipt"] or packet.get("run", {}).get("scope") != self.case["scope"]:
            raise AssertionError("independent worker readback differs from selected run")
        if self.run_id is not None and packet["run"]["run_id"] != self.run_id:
            raise AssertionError("uncertain submit reconciled to another run")
        self.run_id = packet["run"]["run_id"]
        return packet

    def _publication(self, selection):
        packet = self._request("GET", selection["publication_read_url"], selection["publication_token_env"])
        if packet.get("run_id") != self.run_id:
            raise AssertionError("independent publication readback has another run identity")
        return packet["publication"]

    def read_faulted(self, selection):
        while True:
            try:
                worker = self._worker(selection)
                publication = self._publication(selection)
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 404:
                    raise
            else:
                if publication["state"] == "retry_wait" and worker["run"]["attempts"]:
                    snapshot = {"receipt": selection["receipt"], "run": worker["run"],
                                "publication": publication, "observed_at": datetime.now(UTC).isoformat()}
                    content = (json.dumps(snapshot, sort_keys=True, separators=(",", ":")) + "\n").encode()
                    if len(content) > 262144:
                        raise ValueError("fault-time readback exceeds private snapshot bound")
                    path = Path(str(self.journal.path) + ".fault.json")
                    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    try:
                        with os.fdopen(descriptor, "wb", closefd=False) as destination:
                            destination.write(content)
                            destination.flush()
                            os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
                    return worker["run"], publication
            time.sleep(min(60, self.remaining()))

    def restart_workers(self, selection):
        self._journal_effect("worker_restart", "prepared", selection["receipt"])
        response = self._request("POST", selection["fault_url"], selection["fault_token_env"], body={
            "action": "restart", "receipt": selection["receipt"], "run_id": self.run_id})
        if (response.get("run_id") != self.run_id or response.get("restarted") is not True
                or response.get("scope") != self.case["scope"]):
            raise AssertionError("authorized worker restart was not acknowledged")
        self._journal_effect("worker_restart", "acknowledged", selection["receipt"], self.run_id)

    def read_recovered(self, selection):
        while True:
            worker = self._worker(selection)
            publication = self._publication(selection)
            if worker["run"]["state"] == "succeeded" and publication["state"] == "published":
                return worker["run"], publication, worker["repair"]
            time.sleep(min(60, self.remaining()))

    def retain_attempts(self, attempts):
        existing = {entry["attempt_id"]: entry for entry in (
            self.journal.read() if self.journal.path.exists() else [])}
        for attempt in attempts:
            attempt_id = attempt["attempt_id"]
            if attempt_id in existing:
                prior_job = existing[attempt_id]["native_job_id"]
                current_job = (attempt.get("native_job_ref") or {}).get("record_id")
                if prior_job is not None and prior_job != current_job:
                    raise AssertionError("durable worker attempt changed during recovery")
                continue
            self.journal.append({"attempt_id": attempt_id, "run_id": self.run_id,
                                 "operation": attempt["operation"], "status": attempt["status"],
                                 "work_id": attempt["work_id"], "native_job_id": (
                                     attempt.get("native_job_ref") or {}).get("record_id"),
                                 "observed_at": attempt["observed_at"]})

    def recorded_attempts(self):
        return [entry for entry in self.journal.read() if entry["operation"] not in {
            "fault_arm", "run_submit", "worker_restart", "cleanup"}]

    def scope_probes(self, run_id, selection, foreign_case):
        return read_scope_probes(self.case, run_id, selection, foreign_case, self.api,
                                 os.environ.__getitem__, self.remaining)

    def native_jobs(self, after):
        return [{"native_job_ref": ref} for ref in self.native._native("inventory", after)]

    def validate_cleanup_ownership(self, selection):
        packet = self._request("GET", selection["native_read_url"], selection["native_token_env"])
        ownership = packet.get("ownership", {})
        resources = packet.get("resources", {})
        if (packet.get("run_id") != self.run_id
                or set(ownership) != set(selection["owned"]) | set(selection["linked"])
                or set(resources) != set(ownership)
                or any(ownership[resource] != "scenario_owned" or resources[resource] != "present"
                       for resource in selection["owned"])
                or any(ownership[resource] != "customer_linked" or resources[resource] != "retained"
                       for resource in selection["linked"])):
            raise AssertionError("independent native ownership does not authorize fixture cleanup")

    def cleanup_owned(self, selection):
        self._journal_effect("cleanup", "prepared", self.run_id)
        response = self._request("POST", selection["cleanup_url"], selection["cleanup_token_env"], body={
            "run_id": self.run_id, "owned_resource_ids": selection["owned"]})
        if (response.get("run_id") != self.run_id or response.get("accepted") is not True
                or response.get("scope") != self.case["scope"]):
            raise AssertionError("owned-only cleanup was not accepted")
        self._journal_effect("cleanup", "acknowledged", self.run_id)

    def cleanup_readback(self, selection):
        packet = self._request("GET", selection["native_read_url"], selection["native_token_env"])
        if packet.get("run_id") != self.run_id:
            raise AssertionError("native cleanup readback has another run identity")
        return packet["resources"]


def read_scope_probes(case, run_id, selection, foreign_case, client, get_token, remaining):
    scope = case["scope"]
    target = (f"/v1/products/{quote(scope['product_id'], safe='')}/projects/"
              f"{quote(scope['project_id'], safe='')}/services/security/runs/{quote(run_id, safe='')}")
    foreign_product = target.replace("/products/" + quote(scope["product_id"], safe=""),
                                     "/products/" + quote(selection["foreign_product_id"], safe=""), 1)
    probes = []
    for name, path, token in (("foreign_product", foreign_product, get_token(case["api_token_env"])),
                              ("foreign_tenant", target, get_token(foreign_case["api_token_env"])),
                              ("revoked_access", target, get_token(selection["revoked_token_env"]))):
        remaining()
        response = client.get(path, headers={"Authorization": "Bearer " + token})
        if len(response.content) > 8192:
            raise ValueError("scope denial response exceeds its evidence bound")
        body = response.json()
        detail = body.get("detail") if isinstance(body, dict) else None
        allowed = (isinstance(body, dict) and set(body) == {"detail"} and (
            detail in ("Not Found", "Forbidden") if isinstance(detail, str) else
            isinstance(detail, dict) and set(detail) == {"code"} and
            detail["code"] in {"not_found", "forbidden", "access_denied"}))
        serialized = json.dumps(body, sort_keys=True)
        disclosed = [value for value in (run_id, "native_job_ref", "result_id",
                        "attempts", case["scope"]["tenant_id"]) if value in serialized]
        if not allowed:
            disclosed.append("unexpected_denial_payload")
        probes.append({"case": name, "status": response.status_code,
                       "disclosed_resources": disclosed})
    return probes
