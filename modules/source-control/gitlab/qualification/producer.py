#!/usr/bin/env python3
"""Run-bound GitLab producer for an existing Wave2 fixture.

Every mutation is explicit. This is an operator lifecycle, not qualification
attestation: posting a note does not establish any canary passed.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
WAVE2 = ROOT / "platform/scripts/operator/wave2"
spec = importlib.util.spec_from_file_location("wave2_ownership", WAVE2 / "lib/ownership.py")
ownership = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ownership)
IAM = {"aws_iam_policy.boundary[0]", "aws_iam_role.producer[0]", "aws_iam_role_policy.producer[0]"}
ADDRESSES = IAM | {
    "aws_secretsmanager_secret.webhook", "aws_secretsmanager_secret_version.webhook[0]",
    "aws_cloudwatch_log_group.producer[0]", "aws_lambda_function.producer[0]",
    "aws_api_gateway_rest_api.producer[0]", "aws_lambda_permission.producer[0]",
    "aws_api_gateway_deployment.producer[0]", "aws_api_gateway_stage.producer[0]",
}
NATIVE_WRITE_SETTLE_SECONDS = 90
CLEANUP_CHECKED_INFRA_SHA256 = "c6544814d8215b945ecb7257028b286c2d7f73445df993cb3f458b3c0059fa8d"
CLEARED_ROOT_ENV = {"ADP_MODEL_ROOT_BINDINGS_PARAMETER", "ADP_GITLAB_AUTOMATION_TABLE"}
ROOT_ENV = CLEARED_ROOT_ENV | {"ADP_MODEL_ROOT_BINDINGS"}


class Refused(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def state_digest(value):
    """Bind every state value, independent of Terraform's check record order."""
    require(isinstance(value, dict), "invalid Terraform state")
    checks = value.get("check_results")
    if checks is not None:
        require(isinstance(checks, list), "invalid Terraform state check results")
        identities = set()
        for check in checks:
            require(isinstance(check, dict) and all(isinstance(check.get(key), str) and check[key]
                    for key in ("object_kind", "config_addr", "status")), "invalid Terraform state check record")
            identity = (check["object_kind"], check["config_addr"])
            require(identity not in identities, "duplicate Terraform state check identity")
            identities.add(identity)
            objects = check.get("objects")
            if objects is not None:
                require(isinstance(objects, list), "invalid Terraform state check objects")
                addresses = set()
                for item in objects:
                    require(isinstance(item, dict) and all(isinstance(item.get(key), str) and item[key]
                            for key in ("object_addr", "status")), "invalid Terraform state check object")
                    require(item["object_addr"] not in addresses, "duplicate Terraform state check object identity")
                    addresses.add(item["object_addr"])
        # Only this keyed collection has exhibited unstable state-pull ordering.
        # Preserve object ordering, payloads, unknown fields and all other state.
        value = {**value, "check_results": sorted(checks, key=lambda row: (row["object_kind"], row["config_addr"]))}
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def private_json(path, value):
    ownership._atomic_write(Path(path), value)


def read_json(path):
    return json.loads(Path(path).read_text())


def strict_json(value):
    def object_pairs(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = item
        return result

    def constant(value):
        raise ValueError("non-JSON constant")

    return json.loads(value, object_pairs_hook=object_pairs, parse_constant=constant)


def api_gateway_policy(value):
    """Decode one API policy representation without changing literal JSON values.

    Accept an object, one JSON string containing an object, or the GetRestApi
    escaped object without enclosing quotes, optionally URI-encoded once.
    Never replace backslashes or recursively unwrap policy content.
    """
    require(isinstance(value, str), "invalid fixture edge policy encoding")

    def decoded_json(text):
        try:
            document = strict_json(text)
        except json.JSONDecodeError:
            return strict_json(json.loads('"' + text.strip(" \t\r\n") + '"'))
        return strict_json(document) if isinstance(document, str) else document

    try:
        try:
            document = decoded_json(value)
        except json.JSONDecodeError:
            if not value.lstrip().startswith("%"):
                raise
            if re.search(r"%(?![0-9a-fA-F]{2})", value):
                raise ValueError("invalid percent encoding")
            document = decoded_json(urllib.parse.unquote(value, errors="strict"))
        require(isinstance(document, dict), "fixture edge policy must be a JSON object")
        return document
    except (ValueError, TypeError):
        raise Refused("invalid fixture edge policy encoding") from None


def normalize_gateway_env(entries):
    """Accept Kubernetes omission only for the two explicit root-source clears."""
    require(isinstance(entries, list), "invalid fixture gateway environment")
    names, result = set(), []
    for entry in entries:
        require(isinstance(entry, dict) and set(entry) <= {"name", "value", "valueFrom"}
                and isinstance(entry.get("name"), str) and bool(entry["name"]), "invalid fixture gateway environment entry")
        name = entry["name"]
        require(name not in names, "duplicate fixture gateway environment name")
        names.add(name)
        require("value" not in entry or isinstance(entry["value"], str), "invalid fixture gateway environment value")
        require("valueFrom" not in entry or (isinstance(entry["valueFrom"], dict) and bool(entry["valueFrom"])
                and entry.get("value", "") == ""), "invalid fixture gateway environment reference")
        if name in ROOT_ENV:
            require("valueFrom" not in entry, "fixture root binding cannot use valueFrom")
        result.append({**entry, "value": ""} if name in CLEARED_ROOT_ENV and "value" not in entry else entry)
    return result


def private_token(path):
    source = Path(path)
    require(source.is_file() and source.stat().st_mode & 0o077 == 0, "credential file must be private (0600)")
    token = source.read_text().strip()
    require(bool(token) and "\n" not in token, "invalid credential file")
    return token


def run(args, *, cwd=None, env=None):
    result = subprocess.run([str(x) for x in args], cwd=cwd, env=env, capture_output=True, check=False)
    # Never echo provider errors, command arguments, bodies or credentials.
    if result.returncode != 0:
        location = ""
        if env and env.get("ADP_GITLAB_FIXTURE_LOG_DIR"):
            fd, location = tempfile.mkstemp(prefix="command-failure-", suffix=".private.log", dir=env["ADP_GITLAB_FIXTURE_LOG_DIR"])
            with os.fdopen(fd, "wb") as handle:
                handle.write(result.stdout + b"\n" + result.stderr)
        raise Refused(f"{Path(str(args[0])).name} failed (exit {result.returncode}); private diagnostic: {location or 'unavailable'}")
    return result.stdout


def https_origin(value, *, allow_path=False):
    require(isinstance(value, str) and not any(ord(char) <= 32 or ord(char) == 127 for char in value), "HTTPS base URL required")
    url = urllib.parse.urlsplit(value)
    require(url.scheme == "https" and url.hostname and url.username is None and url.password is None
            and "?" not in value and "#" not in value
            and (url.path in ("", "/") or (allow_path and re.fullmatch(r"(?:/[A-Za-z0-9_-]+)+/?", url.path))), "HTTPS base URL required")
    return value.rstrip("/")


class Native:
    def __init__(self, origin, token):
        self.origin, self.token = https_origin(origin, allow_path=True), token

    def call(self, method, path, body=None):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        require(path.startswith("/") and not path.startswith("//"), "relative API path required")
        request = urllib.request.Request(
            self.origin + path,
            data=None if body is None else canonical(body).encode(), method=method,
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(request, timeout=30) as response:
                raw = response.read(2_000_001)
                require(len(raw) <= 2_000_000, "native response too large")
                return json.loads(raw) if raw else None
        except (urllib.error.URLError, ValueError):
            raise Refused("native API refused or response unknown; reconcile live identity before retry") from None

    def pages(self, path):
        rows = []
        for page in range(1, 101):
            chunk = self.call("GET", path + ("&" if "?" in path else "?") + f"per_page=100&page={page}")
            require(isinstance(chunk, list), "invalid native list response")
            rows.extend(chunk)
            if len(chunk) < 100:
                return rows
        raise Refused("native list exceeds bounded pagination")


def check_model_readiness(binding, adp):
    """Check the ordinary owner's exact persona model before creating a producer."""
    for persona in binding["personas"]:
        explanation = adp.call("GET", "/me/persona-models/explain/" + urllib.parse.quote(persona, safe=""))
        model = explanation.get("effective_model_id")
        require(explanation.get("persona_key") == persona and isinstance(model, str) and model
                and explanation.get("effective_is_candidate") is False,
                "choose a qualified model for each allowed agent in Settings > Agent Models before GitLab qualification")
        catalogue = adp.call("GET", "/me/persona-models/catalog?" + urllib.parse.urlencode({
            "persona_key": persona, "require_evidence": "true",
        }))
        matches = [row for row in catalogue.get("models", []) if row.get("canonical_model_id") == model]
        require(catalogue.get("persona_key") == persona and len(matches) == 1,
                "selected agent model is absent from its protected catalogue")
        row = matches[0]
        evidence = row.get("evidence") or {}
        require(row.get("selectable") is True and row.get("invocable") is True and evidence.get("stale") is False
                and row.get("harness_contract_revision") == explanation.get("harness_contract_revision"),
                "selected agent model needs a fresh SDK availability check for this destination; contact the ADP administrator")


def check_native(binding, gitlab, adp, *, cleanup=False):
    user = gitlab.call("GET", "/api/v4/user")
    # Ordinary GitLab current-user responses omit is_admin. An explicitly
    # supplied flag must still be the boolean false, never a falsey substitute.
    require(type(user.get("id")) is int and user["id"] == binding["human_id"] and user.get("is_admin", False) is False
            and user.get("state") == "active" and user.get("bot") is False and user.get("user_type") in (None, "human"),
            "use the exact ordinary native human; no instance administrator")
    if cleanup:
        project = gitlab.call("GET", f"/api/v4/projects/{binding['project_id']}")
        require(project.get("id") == binding["project_id"] and project.get("path_with_namespace") == binding["repo"],
                "cleanup repository identity changed")
        return
    home = adp.call("GET", f"/v1/products/{binding['product_id']}/gitlab")
    require(home.get("status") == "ready" and home.get("group_id") == binding["group_id"]
            and home.get("url") == binding["instance"] + "/" + binding["home_path"], "current Product home changed or is not ready")
    config = adp.call("GET", f"/v1/products/{binding['product_id']}/gitlab/automation")
    require(config.get("enabled") is False and config.get("credential_preparation_project_id") == binding["project_id"]
            and config.get("default_project_id") == binding["adp_project_id"]
            and config.get("status") == "credentials_ready"
            and config.get("repositories") == [{"project_id": binding["project_id"], "agent_user_id": binding["agent_user_id"], "status": "credentials_ready"}],
            "owning Product must have ready, inert one-repository credentials")
    project = gitlab.call("GET", f"/api/v4/projects/{binding['project_id']}")
    require(project.get("id") == binding["project_id"] and project.get("path_with_namespace") == binding["repo"]
            and project.get("visibility") == "private" and project.get("archived") is False
            and binding["repo"].startswith(binding["home_path"] + "/"), "native repository identity or privacy changed")
    issue = gitlab.call("GET", f"/api/v4/projects/{binding['project_id']}/issues/{binding['issue_iid']}")
    require(issue.get("project_id") == binding["project_id"] and issue.get("iid") == binding["issue_iid"]
            and issue.get("state") == "opened", "fixture issue identity changed or is closed")
    bot = gitlab.call("GET", f"/api/v4/users/{binding['agent_user_id']}")
    require(type(bot.get("id")) is int and bot["id"] == binding["agent_user_id"] and bot.get("state") == "active"
            and bot.get("is_admin", False) is False and (bot.get("bot") is True or bot.get("user_type") == "project_bot"), "prepared bot identity changed")
    members = gitlab.pages(f"/api/v4/projects/{binding['project_id']}/members/all")
    require(any(m.get("id") == binding["agent_user_id"] and m.get("access_level") == 30 for m in members), "prepared bot must remain Developer")
    require(any(type(m.get("id")) is int and m["id"] == binding["human_id"]
                and type(m.get("access_level")) is int and m["access_level"] >= 40 for m in members), "exact human must already be a project Maintainer")
    check_model_readiness(binding, adp)


def check_hooks(hooks, owned=None):
    """Unknown note flags are conflicts; no URL-only adoption of existing hooks."""
    for hook in hooks:
        if owned is not None and hook.get("id") == owned.get("id"):
            require(hook.get("url") == owned["url"] and hook.get("note_events") is True
                    and hook.get("enable_ssl_verification") is True, "owned hook changed")
        else:
            require(hook.get("note_events") is False, "another actionable or unknown note hook exists")
    if owned is not None:
        require(sum(h.get("id") == owned.get("id") for h in hooks) == 1, "owned hook missing or duplicated")


def check_cancellation_receipt(binding, receipt, *, invocation, command_id, note_id):
    expected_invocation = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{binding['instance']}#{binding['project_id']}:note:{note_id}"))
    require(isinstance(receipt, dict) and invocation == expected_invocation
            and all(receipt.get(k) == v for k, v in {
                "schema_version": "1.0", "run_id": invocation, "command_id": command_id,
                "tenant_id": binding["tenant_id"],
                "product_id": binding["product_id"], "project_id": binding["adp_project_id"],
                "provider": "gitlab", "provider_instance": binding["instance"],
                "provider_project_id": binding["project_id"], "provider_human_id": str(binding["human_id"]),
                "repo": binding["repo"], "issue_number": binding["issue_iid"],
            }.items()) and type(receipt.get("attempt")) is int and receipt["attempt"] == 1
            and receipt.get("bootstrap_fenced") is True
            and receipt.get("queue_settled") is False and receipt.get("workload_absence_verified") is False
            and all(isinstance(receipt.get(k), str) and receipt[k] for k in ("human_id", "arrived_at", "completed_at"))
            and all(re.fullmatch(r"[a-f0-9]{64}", receipt.get(k, "")) for k in ("envelope_digest", "body_digest")),
            "exact authoritative cancellation receipt required")
    pending = receipt.get("status") == "cancelled_before_bootstrap" and receipt.get("runtime_authority_issued") is False
    exited = (receipt.get("status") == "cancelled_after_workload_exit_before_registration"
              and "runtime_authority_issued" in receipt and receipt["runtime_authority_issued"] is None
              and receipt.get("workload_exit_verified") is True
              and all(isinstance(receipt.get(k), str) and receipt[k] for k in ("workload_binding", "pod_name")))
    require(pending or exited, "exact authoritative pending or exited cancellation receipt required")


def check_retirement_consumers(binding, receipt, resources, ledger=None):
    """Only the cancellation's retained, non-retrying Pod/Job may remain."""
    require(isinstance(resources, dict) and isinstance(resources.get("items"), list)
            and isinstance(resources.get("metadata", {}), dict) and not resources.get("metadata", {}).get("continue"),
            "complete worker/consumer inventory required")
    items = resources["items"]
    require(all(isinstance(r, dict) and isinstance(r.get("metadata", {}), dict)
                and isinstance(r.get("spec", {}), dict) for r in items), "invalid worker/consumer inventory")
    allowed = []
    bindings = [binding["run_id"], binding["run_nonce"], binding["queue_url"], binding["queue_arn"], receipt["run_id"]]
    if receipt["status"] == "cancelled_after_workload_exit_before_registration":
        require(isinstance(ledger, dict) and isinstance(ledger.get("k8s"), list)
                and all(isinstance(e, dict) for e in ledger["k8s"]), "original worker ownership ledger required")

        def owned(kind, name, uid):
            require(isinstance(name, str) and name and isinstance(uid, str) and uid, "retained worker identity missing")
            entries = [e for e in ledger["k8s"] if e.get("kind", "").lower() == kind.lower()
                       and e.get("name") == name and e.get("namespace") == "adp-agents"]
            require(len(entries) == 1 and entries[0].get("created_by_this_run") is True and entries[0].get("uid") == uid,
                    "retained worker UID lacks original ledger ownership")
            matches = [r for r in items if r.get("kind") == kind and r.get("metadata", {}).get("name") == name
                       and r.get("metadata", {}).get("namespace") == "adp-agents"]
            require(len(matches) == 1 and matches[0]["metadata"].get("uid") == uid, "retained worker missing or replaced")
            resource = matches[0]
            labels = resource["metadata"].get("labels", {})
            require(not resource["metadata"].get("deletionTimestamp")
                    and labels.get("adp.io/w2-fixture") == binding["run_id"]
                    and labels.get("adp.io/w2-nonce") == binding["run_nonce"], "retained worker ownership changed")
            allowed.append(resource)
            bindings.extend((name, uid))
            return resource

        pod = owned("Pod", receipt["pod_name"], receipt["workload_binding"])
        owners = pod["metadata"].get("ownerReferences", [])
        require(len(owners) == 1 and owners[0].get("kind") == "Job" and owners[0].get("apiVersion") == "batch/v1"
                and owners[0].get("controller") is True, "retained Pod lacks its exact Job controller")
        job = owned("Job", owners[0].get("name"), owners[0].get("uid"))
        ps, js = pod.get("status", {}), job.get("status", {})
        containers = pod["spec"].get("containers", [])
        statuses = ps.get("containerStatuses", [])
        require(ps.get("phase") in ("Failed", "Succeeded") and pod["spec"].get("restartPolicy") == "Never"
                and pod["spec"].get("serviceAccountName") == "agent-authority-worker-sa"
                and len(containers) == len(statuses) == 1 and containers[0].get("name") == statuses[0].get("name") == "agent-worker"
                and not pod["spec"].get("ephemeralContainers") and not ps.get("ephemeralContainerStatuses"),
                "retained Pod is not the exited canonical worker")
        for spec_key, status_key in (("containers", "containerStatuses"), ("initContainers", "initContainerStatuses")):
            states = ps.get(status_key, [])
            require(sorted(c["name"] for c in pod["spec"].get(spec_key, [])) == sorted(c.get("name", "") for c in states)
                    and all(set(c.get("state", {})) == {"terminated"}
                            and type(c["state"]["terminated"].get("exitCode")) is int
                            and isinstance(c["state"]["terminated"].get("finishedAt"), str)
                            and c["state"]["terminated"].get("finishedAt") for c in states), "retained worker containers have not exited")
        terminal = "Failed" if ps["phase"] == "Failed" else "Complete"
        require(not job["metadata"].get("ownerReferences")
                and type(job["spec"].get("backoffLimit")) is int and job["spec"]["backoffLimit"] == 0
                and all(type(job["spec"].get(k)) is int and job["spec"][k] == 1 for k in ("parallelism", "completions"))
                and job["spec"].get("template", {}).get("spec", {}).get("restartPolicy") == "Never"
                and all(type(js.get(k, 0)) is int and js.get(k, 0) == 0 for k in ("active", "ready", "terminating"))
                and all(not values for values in js.get("uncountedTerminatedPods", {}).values())
                and [c.get("type") for c in js.get("conditions", []) if c.get("type") in ("Failed", "Complete") and c.get("status") == "True"] == [terminal]
                and all(type(js.get(k, 0)) is int and js.get(k, 0) == count for k, count in
                        (("failed", 1 if terminal == "Failed" else 0), ("succeeded", 1 if terminal == "Complete" else 0))),
                "retained Job is not terminal with retries disabled")
    for resource in items:
        if any(resource is item for item in allowed):
            continue
        document = canonical({"metadata": resource.get("metadata", {}), "spec": resource.get("spec", {})})
        require(not any(value in document for value in bindings), "owned worker or queue consumer remains; no message retirement")


def check_retirement_envelope(binding, receipt, message, *, note_id, note_body):
    try:
        body = strict_json(message["Body"])
        require(isinstance(body, dict), "invalid queued envelope")
        expected = hashlib.sha256(canonical(body).encode()).hexdigest()
        source = body["payload"]["source"]
        require(expected == receipt["envelope_digest"] and body["message_id"] == receipt["run_id"]
                and body["tenant_id"] == binding["tenant_id"] and body["channel"] == "gitlab"
                and body["product_id"] == binding["product_id"] and body["project_id"] == binding["adp_project_id"]
                and body["arrived_at"] == receipt["arrived_at"]
                and body["correlation"] == {"correlation_id": receipt["run_id"], "root_human_id": receipt["human_id"], "is_human_rooted": True}
                and body["actor"]["user_id"] == receipt["human_id"] and body["actor"]["is_bot"] is False
                and source["instance"] == binding["instance"] and source["project_id"] == binding["project_id"]
                # Admission rebuilds source without note_id. Its exact UUID
                # (derived from the retained note) and protected envelope digest
                # bind this delivery. If present, an explicit note ID must agree.
                and ("note_id" not in source or source["note_id"] == note_id) and source["issue_iid"] == binding["issue_iid"]
                and body["source_ref"]["repo"] == binding["repo"] and body["source_ref"]["issue"] == binding["issue_iid"]
                and body["payload"]["content"]["body"] == note_body
                and f"<!-- adp-qualification:{binding['run_nonce']} -->" in note_body
                and message["Attributes"]["MessageDeduplicationId"] == receipt["run_id"]
                and bool(message.get("MessageId")) and bool(message.get("ReceiptHandle")),
                "queue message does not match exact cancelled native invocation; left unacknowledged")
    except (KeyError, TypeError, ValueError):
        raise Refused("unverifiable queue message; left unacknowledged") from None
def package(source_sha, destination):
    require(run(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip() == source_sha, "source commit mismatch")
    paths = ["modules/agent-factory/webhook-ingress", "modules/source-control/gitlab/qualification", "platform/scripts/operator/wave2/lib/ownership.py", "platform/scripts/operator/wave2/11-gitlab-producer.py"]
    require(not run(["git", "status", "--porcelain", "--untracked-files=all", "--", *paths], cwd=ROOT),
            "producer source must be committed before packaging")
    source = ROOT / paths[0]
    with tempfile.TemporaryDirectory(prefix="adp-glq-package-") as directory:
        copied = Path(directory) / "webhook-ingress"
        shutil.copytree(source, copied, ignore=shutil.ignore_patterns("dist", "__pycache__", ".terraform", "*.pyc", ".pytest_cache", ".venv"))
        run(["bash", copied / "scripts/package-lambdas.sh"], cwd=copied)
        shutil.copyfile(copied / "dist/gitlab.zip", destination)
    with zipfile.ZipFile(destination, "a") as archive:
        archive.write(HERE / "fixture_handler.py", "fixture_handler.py")
    verify_package(destination)


def verify_package(path, *, source_sha=None):
    """Compare cleanup artifacts to their original commit, never relabel them."""
    source = ROOT / "modules/agent-factory/webhook-ingress/lambda"
    if source_sha is not None:
        require(re.fullmatch(r"[0-9a-f]{40}", source_sha) and
                run(["git", "cat-file", "-t", source_sha], cwd=ROOT).strip() == b"commit",
                "original artifact source commit is unavailable")

    def contents(file):
        return (run(["git", "show", f"{source_sha}:{file.relative_to(ROOT).as_posix()}"], cwd=ROOT)
                if source_sha else file.read_bytes())

    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        require(len(names) == len(set(names)), "duplicate package entries")
        for directory, prefix in [(source / "gitlab", ""), (source / "common", "common/")]:
            files = ([ROOT / name for name in run(["git", "ls-tree", "-r", "--name-only", source_sha,
                      "--", directory.relative_to(ROOT).as_posix()], cwd=ROOT).decode().splitlines() if name.endswith(".py")]
                     if source_sha else directory.rglob("*.py"))
            require(source_sha is None or files, "original source lacks native handler/auth files")
            for file in files:
                if "__pycache__" in file.parts:
                    continue
                name = prefix + file.relative_to(directory).as_posix()
                require(name in names and archive.read(name) == contents(file), "native handler/auth package differs from canonical source")
        require(archive.read("fixture_handler.py") == contents(HERE / "fixture_handler.py"), "fixture adapter differs from selected source")


def review_cleanup_checks(plan):
    """Terraform skips these four check groups on destroy; verify their predicates.

    No unknown check is accepted for setup, a partial plan, a failed/instanced
    check, or another Terraform source. Keep these predicates in sync with the
    pinned infra/main.tf; a source change requires deliberate review here.
    """
    require(digest(HERE / "infra/main.tf") == CLEANUP_CHECKED_INFRA_SHA256,
            "cleanup predicate verifier does not match Terraform source")
    expected = [{"kind": "resource", "mode": "managed", "name": "webhook",
                 "to_display": "aws_secretsmanager_secret.webhook", "type": "aws_secretsmanager_secret"}]
    expected += [{"kind": "var", "name": name, "to_display": "var." + name}
                 for name in ("run_nonce", "source_sha", "webhook_token")]
    checks = plan.get("checks")
    require(isinstance(checks, list) and len(checks) == len(expected)
            and all(isinstance(item, dict) and item.get("address") in expected
                    and set(item) <= {"address", "status", "instances"} for item in checks)
            and len({canonical(item["address"]) for item in checks}) == len(expected),
            "cleanup check groups are missing, extra or malformed")
    require(plan.get("complete") is True and plan.get("errored") is False
            and isinstance(plan.get("resource_changes"), list) and plan["resource_changes"]
            and all(row.get("mode", "managed") == "managed" and row.get("change", {}).get("actions") == ["delete"]
                    for row in plan["resource_changes"]), "cleanup checks require a complete delete-only plan")
    for item in checks:
        instances = item.get("instances", [])
        require(isinstance(instances, list) and (
            item.get("status") == "unknown" and not instances or
            item.get("status") == "pass" and all(isinstance(instance, dict) and instance.get("status") == "pass"
                                                for instance in instances)), "cleanup has failed or instanced unknown checks")
    names = ("run_nonce", "source_sha", "webhook_token", "account_id", "aws_region", "environment",
             "control_endpoint", "queue_arn", "queue_url", "lambda_zip", "lambda_zip_sha256")
    variables = plan.get("variables", {})
    require(isinstance(variables, dict) and all(isinstance(variables.get(name), dict)
            and isinstance(variables[name].get("value"), str) for name in names), "cleanup inputs are unknown or malformed")
    v = {name: variables[name]["value"] for name in names}
    require(re.fullmatch(r"[0-9a-f]{16}", v["run_nonce"]) and re.fullmatch(r"[0-9a-f]{40}", v["source_sha"])
            and len(v["webhook_token"]) >= 43, "cleanup nonce, source or token predicate failed")
    region, account, environment = (re.escape(v[key]) for key in ("aws_region", "account_id", "environment"))
    edge = re.fullmatch(rf"https://[a-z0-9]+\.execute-api\.{region}\.amazonaws\.com/{environment}/internal/v1/agent", v["control_endpoint"])
    queue = re.fullmatch(rf"arn:aws:sqs:{region}:{account}:(adp-.*-w2-fixture-.*\.fifo)", v["queue_arn"])
    require(edge and queue and v["queue_url"] == f"https://sqs.{v['aws_region']}.amazonaws.com/{v['account_id']}/{queue[1]}",
            "cleanup same-account fixture edge/FIFO predicate failed")
    require(Path(v["lambda_zip"]).is_file() and digest(v["lambda_zip"]) == v["lambda_zip_sha256"],
            "cleanup reviewed producer package changed")


def root_binding(binding):
    return {"source": "gitlab", "managed": False, "producer_role": binding["producer_role_arn"],
            **{key: binding[key] for key in ("tenant_id", "product_id", "adp_project_id", "instance", "project_id", "repo", "credential_secret_arn", "agent_user_id", "personas")}}


def clone_patch(deployment, binding):
    env = deployment["spec"]["template"]["spec"]["containers"]
    matches = [(i, c) for i, c in enumerate(env) if c["name"] == "bedrockgateway"]
    require(len(matches) == 1, "fixture must have one canonical gateway container")
    index, container = matches[0]
    values = {"ADP_MODEL_ROOT_BINDINGS_PARAMETER": "", "ADP_GITLAB_AUTOMATION_TABLE": "",
              "ADP_MODEL_ROOT_BINDINGS": canonical([root_binding(binding)])}
    new = [e for e in container.get("env", []) if e["name"] not in values]
    new.extend({"name": k, "value": v} for k, v in values.items())
    return [{"op": "test", "path": "/metadata/uid", "value": deployment["metadata"]["uid"]},
            {"op": "test", "path": "/metadata/resourceVersion", "value": deployment["metadata"]["resourceVersion"]},
            {"op": "replace" if "env" in container else "add", "path": f"/spec/template/spec/containers/{index}/env", "value": new}]


def review_plan(plan, stage, owned=None):
    require(not plan.get("errored") and plan.get("complete", True) and not plan.get("deferred_changes"),
            "Terraform plan is errored, incomplete or deferred")
    if stage == "cleanup":
        review_cleanup_checks(plan)
    else:
        require(all(check.get("status") == "pass" and all(instance.get("status") == "pass" for instance in check.get("instances", []))
                    for check in plan.get("checks", [])), "Terraform plan has unresolved or failed checks")
    require(all(resource.get("change", {}).get("actions") == ["no-op"] for resource in plan.get("resource_drift", [])),
            "unexplained provider refresh drift; reconcile original ownership before execution")
    changes = {c["address"]: c for c in plan.get("resource_changes", []) if c.get("mode", "managed") == "managed"}
    require(set(changes) <= ADDRESSES, "plan reaches outside the producer root")
    required = {"aws_secretsmanager_secret.webhook"} if stage == "container" else ADDRESSES
    if stage != "cleanup":
        require(set(changes) == required, "plan does not contain the complete selected producer stage")
    for address, resource in changes.items():
        change, actions = resource["change"], resource["change"]["actions"]
        if stage == "cleanup":
            require(actions in (["delete"], ["no-op"]), "cleanup plan creates or updates resources")
            if actions == ["delete"]:
                require(owned is not None and address in owned and change["before"]["id"] == owned[address], "cleanup would delete an unowned identity")
        else:
            require(actions in (["create"], ["no-op"]), "producer setup must not replace/update/adopt live resources")
        if address in IAM and stage != "cleanup":
            require(not change.get("after_unknown", {}).get("policy") and not change.get("after_unknown", {}).get("assume_role_policy"), "IAM JSON must be fully materialized")
    if stage == "cleanup":
        require(set(changes) == set(owned or {}), "cleanup does not cover exact owned state")
    return changes


def state_identities(state):
    resources = {}
    for resource in state.get("resources", []):
        require(resource.get("mode", "managed") == "managed" and not resource.get("module"), "foreign module/data in producer state")
        for instance in resource["instances"]:
            address = resource["type"] + "." + resource["name"] + (f"[{instance['index_key']}]" if "index_key" in instance else "")
            require(address in ADDRESSES and address not in resources and not instance.get("deposed"), "foreign/duplicate/deposed state resource")
            resources[address] = instance["attributes"]["id"]
    return resources


def state_generations(state):
    """Keep non-reusable provider identities alongside names used as state IDs."""
    generations = {}
    fields = {"aws_iam_role": ("unique_id",), "aws_iam_policy": ("policy_id",),
              "aws_lambda_function": ("arn", "last_modified")}
    for resource in state.get("resources", []):
        for instance in resource["instances"]:
            address = resource["type"] + "." + resource["name"] + (f"[{instance['index_key']}]" if "index_key" in instance else "")
            selected = fields.get(resource["type"], ())
            if selected:
                require(all(instance["attributes"].get(key) for key in selected), "provider state lacks immutable generation evidence")
                generations[address] = {key: instance["attributes"][key] for key in selected}
    return generations


class Lifecycle:
    def __init__(self, config, directory):
        self.config = Path(config).resolve()
        self.b = read_json(config)
        self.directory = Path(directory).resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(self.directory.stat().st_mode & 0o077 == 0, "artifact directory must be private (0700)")
        self.ledger_path = Path(self.b["ledger"])
        self.ledger = ownership.load_ledger(self.ledger_path, run_id=self.b["run_id"], account_id=self.b["account_id"])
        require(self.ledger.get("region") == self.b["aws_region"] and self.ledger.get("run_nonce") == self.b["run_nonce"], "ledger region/nonce mismatch")
        self.name = f"adp-{self.b['environment']}-glq-{self.b['run_nonce']}"
        self.role = f"arn:aws:iam::{self.b['account_id']}:role/{self.name}"
        require(self.b["producer_role_arn"] == self.role, "producer role must be fixture-specific")
        require(re.fullmatch(r"[0-9a-f]{16}", self.b["run_nonce"]) and re.fullmatch(r"[a-z][a-z0-9-]{0,15}", self.b["environment"]), "invalid run nonce/environment")
        require(re.fullmatch(r"[0-9]{12}", self.b["account_id"]) and re.fullmatch(r"[0-9a-f]{40}", self.b["source_sha"]), "invalid account/source binding")
        for key in ("human_id", "project_id", "issue_iid", "agent_user_id", "group_id", "expires_at"):
            require(type(self.b[key]) is int and self.b[key] > 0, f"invalid {key}")
        require(self.b["human_id"] != self.b["agent_user_id"] and 1 <= len(self.b["personas"]) <= 2
                and set(self.b["personas"]) <= {"agent-codex-developer", "developer"}, "bound human/bot/personas required")
        for key in ("instance", "gateway_origin"):
            self.b[key] = https_origin(self.b[key], allow_path=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_") and not k.startswith("TF_")}
        for key in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "AWS_CA_BUNDLE"):
            if key in os.environ:
                self.env[key] = os.environ[key]
        self.env.update(AWS_PROFILE=self.b["aws_profile"], AWS_REGION=self.b["aws_region"], AWS_DEFAULT_REGION=self.b["aws_region"],
                        TF_DATA_DIR=str(self.directory / "terraform-data"), TF_IN_AUTOMATION="true", ADP_GITLAB_FIXTURE_LOG_DIR=str(self.directory))
        self.key = f"gitlab-qualification/{self.b['environment']}/{self.b['account_id']}/{self.b['run_nonce']}/terraform.tfstate"
        self.config_sha = digest(config)
        self.owned = self.ledger.get("gitlab_producer", {})
        if self.owned:
            require(self.owned["config_sha256"] == self.config_sha, "producer input binding changed")

    def record(self, **values):
        # Reload the original Wave2 ledger so additions from its own lifecycle survive.
        ledger = ownership.load_ledger(self.ledger_path, run_id=self.b["run_id"], account_id=self.b["account_id"])
        prior = ledger.get("gitlab_producer", {})
        require(not prior or prior["config_sha256"] == self.config_sha, "concurrent producer binding changed")
        self.owned = {**prior, "config_sha256": self.config_sha, **values}
        ledger["gitlab_producer"] = self.owned
        private_json(self.ledger_path, ledger)

    def cloud(self):
        import boto3
        self.session = boto3.Session(profile_name=self.b["aws_profile"], region_name=self.b["aws_region"])
        identity = self.session.client("sts").get_caller_identity()
        require(identity["Account"] == self.b["account_id"], "same-profile AWS account mismatch")
        # Bind the role/user, not its expiring session suffix.
        arn = identity["Arn"]
        match = re.fullmatch(r"arn:aws:sts::([0-9]{12}):assumed-role/(.+)/[^/]+", arn)
        principal = f"arn:aws:iam::{match[1]}:role/{match[2]}" if match else arn
        require(principal == self.b["operator_arn"], "operator principal changed")
        return identity

    def live_fixture(self, *, bound=False, terminal=False):
        sqs = self.session.client("sqs")
        queues = [q for q in self.ledger["queues"] if q.get("url") == self.b["queue_url"]]
        require(len(queues) == 1 and queues[0].get("owner_tag_nonce") == self.b["run_nonce"] and queues[0].get("created_by_this_run") is True,
                "fixture queue lacks original exclusive-creation ownership")
        attrs = sqs.get_queue_attributes(QueueUrl=self.b["queue_url"], AttributeNames=["All"])["Attributes"]
        require(attrs["QueueArn"] == self.b["queue_arn"] and sqs.list_queue_tags(QueueUrl=self.b["queue_url"])["Tags"].get("adp-w2-nonce") == self.b["run_nonce"], "live queue replaced")
        endpoint = re.fullmatch(rf"https://([a-z0-9]+)\.execute-api\.{re.escape(self.b['aws_region'])}\.amazonaws\.com/{re.escape(self.b['environment'])}/internal/v1/agent", self.b["control_endpoint"])
        require(endpoint is not None, "exact fixture control endpoint required")
        api = self.session.client("apigateway").get_rest_api(restApiId=endpoint[1])
        require(api.get("tags", {}).get("AdpFixtureRun") == self.b["run_nonce"], "control API is not owned by this fixture")
        deployment = json.loads(run(["kubectl", "--context", self.b["kube_context"], "-n", self.b["namespace"], "get", "deployment", self.b["deployment"], "-o", "json"], env=self.env))
        entries = [e for e in self.ledger["k8s"] if e.get("kind", "").lower() == "deployment" and e.get("name") == self.b["deployment"] and e.get("namespace") == self.b["namespace"]]
        require(len(entries) == 1 and entries[0].get("created_by_this_run") is True and entries[0]["uid"] == deployment["metadata"]["uid"], "fixture deployment UID is not owned")
        containers = deployment["spec"]["template"]["spec"]["containers"]
        gateways = [c for c in containers if c["name"] == "bedrockgateway"]
        require(len(gateways) == 1, "fixture must have one canonical gateway container")
        gateway = gateways[0]
        require(re.fullmatch(r".+@sha256:[0-9a-f]{64}", self.b["gateway_image"])
                and gateway["image"] == self.b["gateway_image"], "fixture gateway differs from reviewed digest")
        if bound:
            env = {e["name"]: e.get("value") for e in normalize_gateway_env(gateway["env"])}
            try:
                roots = strict_json(env.get("ADP_MODEL_ROOT_BINDINGS", "null"))
            except (ValueError, TypeError):
                raise Refused("invalid fixture root binding") from None
            require(env.get("ADP_MODEL_ROOT_BINDINGS_PARAMETER") == "" and env.get("ADP_GITLAB_AUTOMATION_TABLE") == ""
                    and roots == [root_binding(self.b)], "fixture root binding differs or inherits ordinary roots")
            policy = api_gateway_policy(api.get("policy", "{}"))
            statements = policy.get("Statement", [])
            require(isinstance(statements, list) and all(isinstance(s, dict) for s in statements), "invalid fixture edge policy statements")
            restrictions = [s.get("Condition", {}).get("StringNotLike", {}).get("aws:PrincipalArn") for s in statements if s.get("Effect") == "Deny"]
            require(any(isinstance(roles, list) and self.role in roles for roles in restrictions), "fixture edge must explicitly admit exact producer role through its canonical lifecycle")
        if terminal:
            require(all(int(attrs.get(k, "-1")) == 0 for k in ("ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible", "ApproximateNumberOfMessagesDelayed")), "fixture queue has remaining work")
            pods = json.loads(run(["kubectl", "--context", self.b["kube_context"], "-n", "adp-agents", "get", "pods", "-o", "json"], env=self.env))["items"]
            owned_jobs = {e["uid"] for e in self.ledger["k8s"] if e.get("kind", "").lower() == "job"}
            active = [p for p in pods if any(o.get("uid") in owned_jobs for o in p["metadata"].get("ownerReferences", [])) and p.get("status", {}).get("phase") not in ("Succeeded", "Failed")]
            require(not active, "owned worker still active; preserve producer/edge evidence")
        return deployment

    def verify_producer(self):
        output = self.owned.get("output", {})
        require(output.get("source_sha") == self.b["source_sha"] and output.get("run_nonce") == self.b["run_nonce"]
                and output.get("account_id") == self.b["account_id"] and output.get("producer_role_arn") == self.role,
                "completed producer state binding required")
        aws_lambda = self.session.client("lambda")
        actual = aws_lambda.get_function_configuration(FunctionName=output["producer_function_arn"])
        expected = {"ADP_GITLAB_MODEL_POLICY_ENABLED": "true", "ADP_AGENT_CONTROL_ENDPOINT": self.b["control_endpoint"],
                    "SUBMIT_QUEUE_URL": self.b["queue_url"], "GITLAB_WEBHOOK_SECRET_ARN": output["secret_arn"], "ENVIRONMENT": self.b["environment"],
                    "FIXTURE_PROJECT_ID": str(self.b["project_id"]), "FIXTURE_HUMAN_ID": str(self.b["human_id"]),
                    "FIXTURE_ISSUE_IID": str(self.b["issue_iid"]), "FIXTURE_EXPIRES_AT": str(self.b["expires_at"]),
                    "FIXTURE_NOTE_MARKER": f"<!-- adp-qualification:{self.b['run_nonce']} -->"}
        require(actual["FunctionArn"] == output["producer_function_arn"] and actual["Role"] == self.role
                and actual["Handler"] == "fixture_handler.handler" and actual["Runtime"] == "python3.12"
                and actual["CodeSha256"] == base64.b64encode(bytes.fromhex(digest(self.directory / "producer.zip"))).decode()
                and actual.get("Environment", {}).get("Variables") == expected, "live producer code/config differs from reviewed artifact")
        document = json.loads(self.session.client("secretsmanager").get_secret_value(SecretId=output["secret_arn"])["SecretString"])
        require(document == [{"instance": self.b["instance"], "project_id": self.b["project_id"], "token": private_token(self.directory / "webhook-token")}],
                "owned webhook token registry changed")

    def no_retained_consumers(self):
        if "aws_iam_role.producer[0]" not in self.owned.get("resources", {}):
            return
        client = self.session.client("lambda")
        for page in client.get_paginator("list_functions").paginate():
            for function in page["Functions"]:
                require(function.get("Role") != self.role or function["FunctionName"] == self.name, "producer role has a retained Lambda consumer")
        iam = self.session.client("iam")
        require(not iam.list_instance_profiles_for_role(RoleName=self.name)["InstanceProfiles"], "producer role has an instance-profile consumer")
        require(not iam.list_attached_role_policies(RoleName=self.name)["AttachedPolicies"], "producer role acquired unrelated policies")
        inline = iam.list_role_policies(RoleName=self.name)
        require(not inline.get("IsTruncated") and set(inline["PolicyNames"]) <= {"fixture"}, "producer role has unrelated inline policies")
        if "aws_iam_policy.boundary[0]" in self.owned.get("resources", {}):
            for usage in ("PermissionsPolicy", "PermissionsBoundary"):
                consumers = iam.list_entities_for_policy(PolicyArn=self.owned["resources"]["aws_iam_policy.boundary[0]"], PolicyUsageFilter=usage)
                require(not consumers.get("IsTruncated") and not consumers["PolicyGroups"] and not consumers["PolicyUsers"]
                        and all(role["RoleName"] == self.name for role in consumers["PolicyRoles"]), "producer boundary has a retained consumer")

    def live_generations(self, resources):
        generations = {}
        for address in resources:
            if address == "aws_iam_role.producer[0]":
                value = self.session.client("iam").get_role(RoleName=self.name)["Role"]["RoleId"]
            elif address == "aws_iam_policy.boundary[0]":
                value = self.session.client("iam").get_policy(PolicyArn=resources[address])["Policy"]["PolicyId"]
            elif address == "aws_lambda_function.producer[0]":
                value = self.session.client("lambda").get_function_configuration(FunctionName=self.name)["RevisionId"]
            elif address == "aws_cloudwatch_log_group.producer[0]":
                name = "/aws/lambda/" + self.name
                groups = [group for page in self.session.client("logs").get_paginator("describe_log_groups").paginate(logGroupNamePrefix=name)
                          for group in page["logGroups"] if group["logGroupName"] == name]
                require(len(groups) == 1, "original producer log group missing or ambiguous")
                value = groups[0]["creationTime"]
            else:
                continue
            require(bool(value), "live resource lacks immutable generation evidence")
            generations[address] = value
        return generations

    def verify_generations(self):
        actual = self.live_generations(self.owned.get("resources", {}))
        require(actual == self.owned.get("live_generations", {}), "live resource was replaced or changed since original ownership capture")

    def native(self, *, cleanup=False):
        gitlab = Native(self.b["instance"], private_token(self.b["gitlab_token_file"]))
        adp = Native(self.b["gateway_origin"], private_token(self.b["adp_token_file"]))
        check_native(self.b, gitlab, adp, cleanup=cleanup)
        if cleanup:
            return gitlab
        meta = self.session.client("secretsmanager").describe_secret(SecretId=self.b["credential_secret_arn"])
        tags = {tag["Key"]: tag["Value"] for tag in meta.get("Tags", [])}
        require(meta.get("ARN") == self.b["credential_secret_arn"] and not meta.get("DeletedDate")
                and all(tags.get(k) == v for k, v in {"Module": "gitlab", "Purpose": "product-automation", "ProductId": self.b["product_id"], "TenantId": self.b["tenant_id"]}.items()), "prepared credential metadata ownership mismatch")
        return gitlab

    def tf(self, *args):
        return run(["terraform", f"-chdir={HERE / 'infra'}", *args], env=self.env)

    def initialize(self):
        self.tf("init", "-input=false", "-reconfigure", f"-backend-config=bucket={self.b['state_bucket']}",
                f"-backend-config=key={self.key}", f"-backend-config=region={self.b['aws_region']}",
                "-backend-config=encrypt=true", "-backend-config=use_lockfile=true")
        actual = read_json(self.directory / "terraform-data/terraform.tfstate")["backend"]
        require(actual["type"] == "s3" and all(actual["config"].get(k) == v for k, v in {"bucket": self.b["state_bucket"], "key": self.key, "region": self.b["aws_region"]}.items()), "backend binding mismatch")

    def state(self, *, transition=False):
        from botocore.exceptions import ClientError
        try:
            self.session.client("s3").head_object(Bucket=self.b["state_bucket"], Key=self.key)
        except ClientError as error:
            require(error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound")
                    and not self.owned.get("lineage"), "backend unreadable or original state disappeared")
            return {"version": 4, "lineage": None, "serial": 0, "resources": []}
        value = json.loads(self.tf("state", "pull"))
        require(self.owned or not value.get("resources"), "pre-existing producer state has no original ownership ledger")
        if self.owned.get("lineage"):
            require(value["lineage"] == self.owned["lineage"], "original producer state lineage changed")
        actual = state_identities(value)
        generations = state_generations(value)
        recorded = self.owned.get("resources", {})
        for address, generation in self.owned.get("state_generations", {}).items():
            require(address not in actual or generations.get(address) == generation, "original provider identity/generation changed")
        if transition:
            require(all(actual[a] == identity for a, identity in recorded.items() if a in actual), "original resource identity replaced during operation")
            operation = self.owned.get("operation", {})
            require(set(actual) - set(recorded) <= set(operation.get("may_create", []))
                    and set(recorded) - set(actual) <= set(operation.get("may_delete", [])), "state changes exceed reviewed operation")
        else:
            require(actual == recorded, "original state ownership changed; reconcile before planning")
        return value

    def inputs(self, stage):
        prepared = read_json(self.directory / "prepared.json")
        require(prepared["config_sha256"] == self.config_sha and prepared["package_sha256"] == digest(self.directory / "producer.zip"), "prepared source/config/package changed")
        operator_sha = run(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip()
        require(re.fullmatch(r"[0-9a-f]{40}", operator_sha), "invalid operator source commit")
        if stage != "cleanup":
            require(operator_sha == self.b["source_sha"], "checkout changed after preparation")
        require(not run(["git", "status", "--porcelain", "--untracked-files=all", "--", "modules/source-control/gitlab/qualification",
                         "modules/agent-factory/webhook-ingress", "platform/scripts/operator/wave2/lib/ownership.py", "platform/scripts/operator/wave2/11-gitlab-producer.py"], cwd=ROOT), "selected source is dirty")
        allowed_tf = {str(HERE / "infra/main.tf")}
        live_tf = {str(p) for p in (HERE / "infra").iterdir() if p.is_file() and not p.name.startswith(".")
                   and p.name.endswith((".tf", ".tf.json", ".tfvars", ".tfvars.json"))}
        require(live_tf == allowed_tf, "producer root has unreviewed Terraform overlays")
        if stage == "cleanup":
            # A corrected cleanup operator can retire an older artifact without
            # rewriting its config, package, source tags, backend or ledger.
            # Terraform must still be byte-identical to that artifact's source.
            original_infra = run(["git", "show", f"{self.b['source_sha']}:modules/source-control/gitlab/qualification/infra/main.tf"], cwd=ROOT)
            require(original_infra == (HERE / "infra/main.tf").read_bytes(), "cleanup Terraform differs from original artifact source")
            verify_package(self.directory / "producer.zip", source_sha=self.b["source_sha"])
            self.cleanup_provenance = {"operator_source_sha": operator_sha, "artifact_source_sha": self.b["source_sha"],
                                       "terraform_source_sha256": digest(HERE / "infra/main.tf"),
                                       "package_sha256": prepared["package_sha256"], "config_sha256": self.config_sha}
        else:
            verify_package(self.directory / "producer.zip")
        values = {k: self.b[k] for k in ("account_id", "aws_region", "environment", "run_nonce", "source_sha", "instance", "project_id", "human_id", "issue_iid", "expires_at", "control_endpoint", "queue_url", "queue_arn")}
        values.update(container_only=stage == "container", lambda_zip=str(self.directory / "producer.zip"), lambda_zip_sha256=prepared["package_sha256"], webhook_token=private_token(self.directory / "webhook-token"))
        path = self.directory / "producer.tfvars.json"
        private_json(path, values)
        return path

    def prepare(self):
        require(time.time() + 900 < self.b["expires_at"] <= time.time() + 86400, "fixture expiry must be 15 minutes to 24 hours ahead")
        require(not (self.directory / "prepared.json").exists(), "already prepared; preserve existing token/package and use plan")
        package(self.b["source_sha"], self.directory / "producer.zip")
        token = self.directory / "webhook-token"
        with open(token, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as handle:
            handle.write(secrets.token_urlsafe(48))
        private_json(self.directory / "prepared.json", {"config_sha256": self.config_sha, "package_sha256": digest(self.directory / "producer.zip")})

    def plan(self, stage):
        self.cloud()
        self.live_fixture(terminal=stage == "cleanup")
        if stage != "cleanup":
            require(time.time() + 300 < self.b["expires_at"], "fixture expiry too near")
            gitlab = self.native()
            check_hooks(gitlab.pages(f"/api/v4/projects/{self.b['project_id']}/hooks"), self.owned.get("hook"))
        else:
            require(not self.owned.get("hook") and not self.owned.get("hook_intent"), "stop/reconcile owned native hook before cleanup planning")
            self.verify_generations()
            self.no_retained_consumers()
        self.initialize()
        values = self.inputs(stage)
        state = self.state()
        path = self.directory / f"{stage}.plan"
        self.tf("plan", "-input=false", f"-var-file={values}", f"-out={path}", *(["-destroy"] if stage == "cleanup" else []))
        document = json.loads(self.tf("show", "-json", path))
        changes = review_plan(document, stage, self.owned.get("resources"))
        private_json(path.with_suffix(".plan.json"), document)
        receipt = {"stage": stage, "config_sha256": self.config_sha, "plan_sha256": digest(path),
                   "inputs_sha256": digest(values), "source_sha": self.b["source_sha"], "state_sha256": state_digest(state),
                   "backend": {"bucket": self.b["state_bucket"], "key": self.key}, "iam_noop": all(c["change"]["actions"] == ["no-op"] for a, c in changes.items() if a in IAM)}
        if stage == "cleanup":
            receipt["cleanup_provenance"] = self.cleanup_provenance
        private_json(path.with_suffix(".receipt.json"), receipt)
        if stage == "full":
            prerequisites = {a: {"values": changes[a]["change"]["after"], "import_id": f"arn:aws:iam::{self.b['account_id']}:policy/{self.name}" if a.startswith("aws_iam_policy.") else self.name + (":fixture" if a.startswith("aws_iam_role_policy.") else "")} for a in sorted(IAM)}
            private_json(self.directory / "iam-prerequisites.json", {"config_sha256": self.config_sha, "plan_sha256": digest(path), "resources": prerequisites})
        return receipt

    def import_iam(self, reviewed_hash):
        self.cloud()
        self.live_fixture()
        handoff = self.directory / "iam-prerequisites.json"
        require(digest(handoff) == reviewed_hash, "reviewed IAM handoff changed")
        document = read_json(handoff)
        require(document["config_sha256"] == self.config_sha and document["plan_sha256"] == digest(self.directory / "full.plan"), "IAM plan binding changed")
        iam = self.session.client("iam")
        role = iam.get_role(RoleName=self.name)["Role"]
        policy = iam.get_policy(PolicyArn=f"arn:aws:iam::{self.b['account_id']}:policy/{self.name}")["Policy"]
        policy_json = iam.get_policy_version(PolicyArn=policy["Arn"], VersionId=policy["DefaultVersionId"])["PolicyVersion"]["Document"]
        inline = iam.get_role_policy(RoleName=self.name, PolicyName="fixture")["PolicyDocument"]
        expected = document["resources"]
        require(policy_json == json.loads(expected["aws_iam_policy.boundary[0]"]["values"]["policy"])
                and inline == policy_json and role["AssumeRolePolicyDocument"] == json.loads(expected["aws_iam_role.producer[0]"]["values"]["assume_role_policy"])
                and role.get("PermissionsBoundary", {}).get("PermissionsBoundaryArn") == policy["Arn"], "live IAM prerequisites differ from materialized policies/trust/boundary")
        for value in (role, policy):
            require({tag["Key"]: tag["Value"] for tag in value.get("Tags", [])}.get("AdpFixtureRun") == self.b["run_nonce"], "IAM prerequisites lack exact owner tags")
        require(not iam.list_attached_role_policies(RoleName=self.name)["AttachedPolicies"] and iam.list_role_policies(RoleName=self.name)["PolicyNames"] == ["fixture"], "producer role has unrelated policies")
        self.initialize()
        values = self.inputs("full")
        present = set(self.tf("state", "list").decode().splitlines())
        require(present <= ADDRESSES, "foreign producer state addresses")
        self.state()  # exact original lineage/resources before the first import
        self.record(operation={"stage": "import-iam", "may_create": sorted(IAM - present), "may_delete": []})
        try:
            for address in sorted(IAM):
                if address not in present:
                    self.tf("import", "-input=false", f"-var-file={values}", address, expected[address]["import_id"])
        finally:
            self.capture_state()
        return self.plan("full")  # cannot replay the pre-import create plan

    def capture_state(self):
        state = self.state(transition=True)
        resources = state_identities(state)
        live = self.live_generations(resources)
        for address, generation in self.owned.get("live_generations", {}).items():
            require(address not in resources or live.get(address) == generation, "live resource generation changed during operation")
        self.record(lineage=state["lineage"], resources=resources, state_generations=state_generations(state), live_generations=live, operation=None)
        return resources

    def apply(self, stage, reviewed_hash):
        self.cloud()
        self.live_fixture(terminal=stage == "cleanup")
        if stage != "cleanup":
            require(time.time() + 300 < self.b["expires_at"], "fixture expired or expiry too near")
            gitlab = self.native()
            check_hooks(gitlab.pages(f"/api/v4/projects/{self.b['project_id']}/hooks"), self.owned.get("hook"))
        else:
            require(not self.owned.get("hook") and not self.owned.get("hook_intent"), "owned native hook must be stopped before cleanup")
            self.verify_generations()
            self.no_retained_consumers()
        self.initialize()
        values = self.inputs(stage)
        path = self.directory / f"{stage}.plan"
        receipt = read_json(path.with_suffix(".receipt.json"))
        if stage == "cleanup":
            require(receipt.get("cleanup_provenance") == self.cleanup_provenance,
                    "cleanup operator/artifact provenance changed; make a fresh plan")
        require(receipt["plan_sha256"] == reviewed_hash == digest(path) and receipt["config_sha256"] == self.config_sha
                and receipt["inputs_sha256"] == digest(values) and receipt["state_sha256"] == state_digest(self.state()), "reviewed plan/config/inputs/original state changed; make a fresh plan")
        changes = review_plan(json.loads(self.tf("show", "-json", path)), stage, self.owned.get("resources"))
        require(stage != "full" or receipt["iam_noop"], "full apply requires imported IAM and a fresh zero-IAM plan")
        self.record(operation={"stage": stage, "plan_sha256": reviewed_hash,
                               "may_create": [a for a, c in changes.items() if c["change"]["actions"] == ["create"]],
                               "may_delete": [a for a, c in changes.items() if c["change"]["actions"] == ["delete"]]})
        try:
            self.tf("apply", "-input=false", path)
        finally:
            self.capture_state()  # retain partial-apply ownership for reviewed cleanup
        if stage == "cleanup":
            require(not self.owned["resources"], "producer cleanup left resources in original state")
        else:
            output = json.loads(self.tf("output", "-json", "ownership"))
            self.record(output=output)
        return {"stage": stage, "applied": True, "remaining_resources": len(self.owned["resources"])}

    def bind(self, reviewed_hash):
        self.cloud()
        deployment = self.live_fixture()
        patch = clone_patch(deployment, self.b)
        if reviewed_hash is None:
            private_json(self.directory / "gateway-root.patch.json", patch)
            private_json(self.directory / "edge-caller-fragment.json", {"producer_role_arn": self.role, "instruction": "Add this exact role to allowed_caller_role_arns in this nonce's fixture.tfvars, then use fixture-lifecycle.sh plan/apply; preserve the other fixture worker roles."})
            return {"patch_sha256": digest(self.directory / "gateway-root.patch.json")}
        path = self.directory / "gateway-root.patch.json"
        require(digest(path) == reviewed_hash and read_json(path) == patch, "reviewed clone patch or live UID/resourceVersion changed; regenerate and review")
        run(["kubectl", "--context", self.b["kube_context"], "-n", self.b["namespace"], "patch", "deployment", self.b["deployment"], "--type=json", "--patch-file", path], env=self.env)
        run(["kubectl", "--context", self.b["kube_context"], "-n", self.b["namespace"], "rollout", "status", "deployment/" + self.b["deployment"], "--timeout=180s"], env=self.env)
        self.live_fixture(bound=True)
        self.record(gateway_bound=True)
        return {"gateway_bound": True}

    def reconcile_bind(self, reviewed_hash):
        """Observe an already applied reviewed patch; never replay a mutation."""
        require(isinstance(reviewed_hash, str) and re.fullmatch(r"[0-9a-f]{64}", reviewed_hash), "reviewed clone patch hash required")
        path = self.directory / "gateway-root.patch.json"
        require(digest(path) == reviewed_hash, "reviewed clone patch changed")
        try:
            patch = strict_json(path.read_text())
        except (ValueError, TypeError):
            raise Refused("invalid reviewed clone patch") from None
        require(isinstance(patch, list) and len(patch) == 3 and all(isinstance(op, dict) for op in patch), "invalid reviewed clone patch")
        resource_version, operation = patch[1].get("value"), patch[2].get("op")
        require(isinstance(resource_version, str) and bool(resource_version) and operation in ("add", "replace"), "invalid reviewed clone patch preconditions")
        operator_sha = run(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip()
        require(re.fullmatch(r"[0-9a-f]{40}", operator_sha) and not run(
            ["git", "status", "--porcelain", "--untracked-files=all", "--", "modules/source-control/gitlab/qualification",
             "platform/scripts/operator/wave2/lib/ownership.py", "platform/scripts/operator/wave2/11-gitlab-producer.py"], cwd=ROOT),
            "reconciliation operator source must be committed")

        def verify_reviewed_env(deployment):
            containers = deployment["spec"]["template"]["spec"]["containers"]
            matches = [(i, c) for i, c in enumerate(containers) if c["name"] == "bedrockgateway"]
            require(len(matches) == 1, "fixture must have one canonical gateway container")
            index, gateway = matches[0]
            actual = normalize_gateway_env(gateway.get("env", []))
            expected = [{"op": "test", "path": "/metadata/uid", "value": deployment["metadata"]["uid"]},
                        {"op": "test", "path": "/metadata/resourceVersion", "value": resource_version},
                        {"op": operation, "path": f"/spec/template/spec/containers/{index}/env", "value": actual}]
            require(patch == expected, "live fixture UID or full environment differs from reviewed clone patch")

        self.cloud()
        before = self.live_fixture(bound=True)
        verify_reviewed_env(before)
        run(["kubectl", "--context", self.b["kube_context"], "-n", self.b["namespace"], "rollout", "status",
             "deployment/" + self.b["deployment"], "--timeout=180s"], env=self.env)
        current = self.live_fixture(bound=True)
        verify_reviewed_env(current)
        generation, status = current["metadata"].get("generation"), current.get("status", {})
        replicas = current["spec"].get("replicas", 1)
        require(type(generation) is int and generation > 0 and generation == before["metadata"].get("generation")
                and type(status.get("observedGeneration")) is int and status["observedGeneration"] == generation
                and type(replicas) is int and replicas > 0 and current["spec"].get("paused", False) is False
                and all(type(status.get(key)) is int and status[key] == replicas
                        for key in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas"))
                and type(status.get("unavailableReplicas", 0)) is int and status.get("unavailableReplicas", 0) == 0,
                "fixture rollout is incomplete or generation changed during reconciliation")
        conditions = status.get("conditions", [])
        require(isinstance(conditions, list) and all(isinstance(c, dict) for c in conditions)
                and all(sum(c.get("type") == kind for c in conditions) == 1 for kind in ("Available", "Progressing"))
                and sum(c.get("type") == "Available" and c.get("status") == "True" for c in conditions) == 1
                and sum(c.get("type") == "Progressing" and c.get("status") == "True"
                        and c.get("reason") == "NewReplicaSetAvailable" for c in conditions) == 1,
                "fixture rollout completion conditions are missing")
        self.verify_producer()
        self.verify_generations()
        receipt = {"gateway_bound": True, "cloud_mutations": False, "operator_source_sha": operator_sha,
                   "artifact_source_sha": self.b["source_sha"], "config_sha256": self.config_sha,
                   "patch_sha256": reviewed_hash, "deployment_uid": current["metadata"]["uid"],
                   "deployment_generation": generation, "deployment_resource_version": current["metadata"]["resourceVersion"],
                   "producer_verified": True, "generations_verified": True}
        self.record(gateway_bound=True)
        private_json(self.directory / "gateway-bind-reconciliation.json", receipt)
        return receipt

    def hook(self, action):
        self.cloud()
        if action != "stop":
            self.live_fixture(bound=True)
            self.verify_producer()
        gitlab = self.native(cleanup=action == "stop")
        path = f"/api/v4/projects/{self.b['project_id']}/hooks"
        hooks = gitlab.pages(path)
        if action == "stop":
            owned = self.owned.get("hook")
            intent = self.owned.get("hook_intent")
            if owned is None and intent:
                require(intent.get("url") == self.owned.get("output", {}).get("webhook_url"), "creation intent does not name the owned producer URL")
                candidates = [h for h in hooks if h.get("url") == intent["url"] and h.get("id") not in intent["before_ids"]]
                require(len(candidates) <= 1, "hook creation outcome is ambiguous; preserve all candidates")
                if candidates:
                    require(type(candidates[0].get("id")) is int and candidates[0]["id"] > 0, "recoverable hook needs immutable ID")
                    owned = {"id": candidates[0]["id"], "url": intent["url"]}
                    # Cleanup requires only the recorded creation operation and
                    # current human/repository identity, never a live bot/edge.
                    # Record first so a lost DELETE response remains recoverable.
                    self.record(hook=owned, hook_intent=None)
                else:
                    require(time.time() - intent["created_after"] >= NATIVE_WRITE_SETTLE_SECONDS,
                            "unknown native write may still be in flight; retry stop-hook after the 90-second settle window")
                    require(not any(h.get("url") == intent["url"] for h in hooks)
                            and not any(h.get("url") == intent["url"] for h in gitlab.pages(path)),
                            "fixture hook appeared during absence verification; retry stop-hook to reconcile its identity")
                    self.record(hook_intent=None, hook_stopped_at=int(time.time()),
                                hook_absence={"url": intent["url"], "fresh_reads": 2, "settled_creation_intent": intent})
            if owned:
                matches = [h for h in hooks if h.get("id") == owned["id"]]
                if matches:
                    check_hooks(matches, owned)
                    gitlab.call("DELETE", path + f"/{owned['id']}")
                require(not any(h.get("id") == owned["id"] for h in gitlab.pages(path)), "owned hook still present")
                self.record(hook=None, hook_stopped_at=int(time.time()))
            require(not self.owned.get("hook_intent"), "unknown hook-create outcome remains")
            return {"hook_stopped": True}
        require(time.time() + 300 < self.b["expires_at"], "fixture expired or expiry too near")
        output = self.owned.get("output", {})
        url = output.get("webhook_url")
        require(url and output.get("producer_role_arn") == self.role, "producer apply not complete")
        if action == "reconcile":
            intent = self.owned.get("hook_intent")
            require(intent and intent["url"] == url, "no owned creation intent to reconcile")
            matches = [h for h in hooks if h.get("url") == url and h.get("id") not in intent["before_ids"]]
            require(len(matches) == 1, "hook outcome not uniquely recoverable; preserve intent and report")
            candidate = {"id": matches[0]["id"], "url": url}
            check_hooks(hooks, candidate)
            # The URL is unique to the exclusively created, state-bound API.
            # Reset ONLY this post-intent hook's token to prove the retry owns the
            # configured secret; an old/foreign hook is never eligible.
            gitlab.call("PUT", path + f"/{candidate['id']}", {"token": private_token(self.directory / "webhook-token")})
            self.record(hook=candidate, hook_intent=None)
            return {"hook_reconciled": True, "hook_id": candidate["id"]}
        if self.owned.get("hook"):
            check_hooks(hooks, self.owned["hook"])
            return {"hook_ready": True, "hook_id": self.owned["hook"]["id"]}
        require(not self.owned.get("hook_intent"), "unknown hook-create outcome; use reconcile-hook, never repeat create")
        check_hooks(hooks)
        require(not any(h.get("url") == url for h in hooks), "refusing adoption of a pre-existing hook at fixture URL")
        self.record(hook_intent={"url": url, "before_ids": [h["id"] for h in hooks], "created_after": int(time.time())})
        result = gitlab.call("POST", path, {"url": url, "token": private_token(self.directory / "webhook-token"), "note_events": True,
                                           "push_events": False, "merge_requests_events": False, "enable_ssl_verification": True})
        require(type(result.get("id")) is int and result["id"] > 0, "hook create returned no immutable ID; reconcile required")
        candidate = {"id": result["id"], "url": url}
        # Record the returned ID before postcondition checks so a racing foreign
        # hook cannot make this owned hook disappear from cleanup evidence.
        self.record(hook=candidate, hook_intent=None)
        check_hooks(gitlab.pages(path), candidate)
        return {"hook_ready": True, "hook_id": candidate["id"]}

    def reconcile_state(self):
        self.cloud()
        self.initialize()
        require(self.owned.get("operation"), "no recorded operation to reconcile")
        self.capture_state()
        return {"original_state_reconciled": True, "resources": len(self.owned["resources"])}

    def retire_cancelled_message(self, invocation, command_id):
        """Acknowledge one exact canceled envelope; never purge or run a worker."""
        require(str(uuid.UUID(command_id)) == command_id and str(uuid.UUID(invocation)) == invocation, "canonical invocation/command UUIDs required")
        self.cloud()
        self.initialize()
        self.state()
        self.live_fixture()  # Retain the original fixture digest; API may be newer.
        require(not any(self.owned.get(k) for k in ("hook", "hook_intent", "trigger_intent"))
                and type(self.owned.get("note_id")) is int, "stop/reconcile the original owned hook and note first")
        native = self.native(cleanup=True)
        api = Native(self.b["gateway_origin"], private_token(self.b["adp_token_file"]))
        receipt_path = f"/activity/invocations/{invocation}/agent/cancellation/{command_id}"
        receipt = api.call("GET", receipt_path)
        note_id = self.owned["note_id"]
        check_cancellation_receipt(self.b, receipt, invocation=invocation, command_id=command_id, note_id=note_id)
        marker = f"\n<!-- adp-qualification:{self.b['run_nonce']} -->"
        note = native.call("GET", f"/api/v4/projects/{self.b['project_id']}/issues/{self.b['issue_iid']}/notes/{note_id}")
        require(note.get("id") == note_id and note.get("author", {}).get("id") == self.b["human_id"]
                and isinstance(note.get("body"), str) and note["body"].endswith(marker)
                and hashlib.sha256(note["body"][:-len(marker)].encode()).hexdigest() == self.owned["note_body_sha256"], "owned native note changed")
        sqs = self.session.client("sqs")

        def consumers_stopped():
            if receipt["status"] == "cancelled_after_workload_exit_before_registration":
                self.ledger = ownership.load_ledger(self.ledger_path, run_id=self.b["run_id"], account_id=self.b["account_id"])
                require(self.ledger.get("region") == self.b["aws_region"] and self.ledger.get("run_nonce") == self.b["run_nonce"],
                        "ledger region/nonce mismatch")
            self.live_fixture()
            check_hooks(native.pages(f"/api/v4/projects/{self.b['project_id']}/hooks"))
            resources = json.loads(run(["kubectl", "--context", self.b["kube_context"], "-n", "adp-agents", "get",
                                       "jobs,pods,scaledjobs.keda.sh", "-o", "json"], env=self.env))
            check_retirement_consumers(self.b, receipt, resources, getattr(self, "ledger", None))
            mappings = self.session.client("lambda").list_event_source_mappings(EventSourceArn=self.b["queue_arn"])
            require(not mappings.get("EventSourceMappings") and not mappings.get("NextMarker"), "queue has an event source consumer")
            require(api.call("GET", receipt_path) == receipt, "authoritative cancellation receipt changed")

        def quiescent():
            consumers_stopped()
            attrs = sqs.get_queue_attributes(QueueUrl=self.b["queue_url"], AttributeNames=["All"])["Attributes"]
            require(attrs.get("FifoQueue") == "true" and int(attrs.get("ApproximateNumberOfMessagesNotVisible", "-1")) == 0
                    and int(attrs.get("ApproximateNumberOfMessagesDelayed", "-1")) == 0
                    and 0 <= int(attrs.get("ApproximateNumberOfMessages", "-1")) <= 1, "queue is not a single quiescent owned delivery")
            return attrs

        attrs = quiescent()
        intent = self.owned.get("queue_retirement")
        binding = {"invocation_id": invocation, "command_id": command_id, "run_nonce": self.b["run_nonce"],
                   "cancellation_sha256": hashlib.sha256(canonical(receipt).encode()).hexdigest(), "envelope_digest": receipt["envelope_digest"]}
        require(intent is None or all(intent.get(k) == v for k, v in binding.items()), "another queue retirement owns this ledger")
        require(not intent or intent.get("status") != "absence_observation_pending",
                "incomplete absence observation may have received a message; preserve intent for explicit review")
        require(int(attrs["ApproximateNumberOfMessages"]) == 0 or not intent or intent.get("status") not in {
                    "settled", "empty_observed_after_verified_receive", "empty_observed_without_verified_receive"},
                "late delivery after completed retirement requires explicit review")
        messages = None
        if int(attrs["ApproximateNumberOfMessages"]) == 0 and intent is None:
            # Record the real observation operation BEFORE receiving. A lost
            # response or process crash must not become a clean no-receive claim
            # on retry. This intent contains no fabricated verified message.
            observation = {**binding, "status": "absence_observation_pending", "observation_started_at": time.time(),
                           "delete_attempted": False, "delete_acknowledged": False}
            self.record(queue_retirement=observation)
            for _ in range(2):
                messages = sqs.receive_message(QueueUrl=self.b["queue_url"], MaxNumberOfMessages=1,
                                               WaitTimeSeconds=20, VisibilityTimeout=30, AttributeNames=["All"]).get("Messages", [])
                if messages:
                    break  # Only the unchanged exact-envelope path below may acknowledge it.
                final = quiescent()
                require(int(final["ApproximateNumberOfMessages"]) == 0,
                        "queue changed during absence observation; preserve intent for explicit review")
            if not messages:
                result = {**observation, "status": "empty_observed_without_verified_receive",
                          "observed_at": time.time(), "queue_empty_observed": True, "bootstrap_fenced": True,
                          "deletion_outcome": "not_attempted", "absence_cause": "unknown",
                          "empty_long_polls": 2, "empty_long_poll_seconds": 20, "quiescent_snapshots": 3}
                self.record(queue_retirement=result)
                return result
        elif int(attrs["ApproximateNumberOfMessages"]) == 0 and intent.get("status") == "empty_observed_without_verified_receive":
            return intent  # Reauthorized current quiescence; preserve the original observation record.
        elif int(attrs["ApproximateNumberOfMessages"]) == 0:
            require(intent is not None and intent.get("message_id"), "no exact verified receive history; queue absence alone is insufficient")
            if intent.get("delete_acknowledged") is True:
                result = {**intent, "status": "settled", "queue_empty_observed": True}
                self.record(queue_retirement=result)
                return result
            require(time.time() >= intent.get("received_at", float("inf")) + 32,
                    "prior receive visibility window has not elapsed; retain unknown delete outcome")
        if messages is None:
            self.record(queue_retirement={**binding, **({"message_id": intent["message_id"], "received_at": intent["received_at"]}
                                                       if intent and intent.get("message_id") else {}),
                                          "delete_acknowledged": bool(intent and intent.get("delete_acknowledged") is True), "status": "receive_pending"})
            messages = sqs.receive_message(QueueUrl=self.b["queue_url"], MaxNumberOfMessages=1,
                                           WaitTimeSeconds=20 if int(attrs["ApproximateNumberOfMessages"]) == 0 else 0,
                                           VisibilityTimeout=30, AttributeNames=["All"]).get("Messages", [])
        if not messages and int(attrs["ApproximateNumberOfMessages"]) == 0 and intent is not None and intent.get("message_id"):
            final = quiescent()
            require(int(final["ApproximateNumberOfMessages"]) == 0, "queue observation is inconsistent; retain unknown delete outcome")
            result = {**intent, "status": "empty_observed_after_verified_receive", "delete_acknowledged": False,
                      "deletion_outcome": "unconfirmed", "queue_empty_observed": True, "bootstrap_fenced": True,
                      "empty_long_poll_seconds": 20}
            self.record(queue_retirement=result)
            return result
        require(len(messages) == 1, "receive outcome unavailable; retry only after visibility and ownership checks")
        message = messages[0]
        check_retirement_envelope(self.b, receipt, message, note_id=note_id, note_body=note["body"])
        require(not intent or not intent.get("message_id") or intent["message_id"] == message["MessageId"], "unexpected replacement delivery; left unacknowledged")
        verified = {**binding, "message_id": message["MessageId"], "status": "delete_pending", "received_at": time.time()}
        self.record(queue_retirement=verified)
        # Reauthorize after receive. A failed check leaves the message untouched
        # until its short visibility timeout; no receipt handle is persisted.
        consumers_stopped()
        require(native.call("GET", f"/api/v4/projects/{self.b['project_id']}/issues/{self.b['issue_iid']}/notes/{note_id}") == note,
                "owned native note changed; message left unacknowledged")
        sqs.delete_message(QueueUrl=self.b["queue_url"], ReceiptHandle=message["ReceiptHandle"])
        self.record(queue_retirement={**verified, "status": "delete_acknowledged", "delete_acknowledged": True})
        final = quiescent()
        require(int(final["ApproximateNumberOfMessages"]) == 0, "exact delete acknowledged; queue drain observation pending")
        result = {**verified, "status": "settled", "delete_acknowledged": True, "queue_empty_observed": True, "bootstrap_fenced": True}
        self.record(queue_retirement=result)
        return result

    def trigger(self, note_file):
        self.cloud()
        self.live_fixture(bound=True)
        self.verify_producer()
        gitlab = self.native()
        require(time.time() + 300 < self.b["expires_at"] and self.owned.get("hook"), "live owned hook and unexpired fixture required")
        check_hooks(gitlab.pages(f"/api/v4/projects/{self.b['project_id']}/hooks"), self.owned["hook"])
        note = Path(note_file).read_text()
        require(0 < len(note.encode()) <= 16000 and any(mention in note for mention in ("@agent-codex-developer", "@agent-developer", "@agent ")), "bounded native agent note required")
        marker = f"<!-- adp-qualification:{self.b['run_nonce']} -->"
        path = f"/api/v4/projects/{self.b['project_id']}/issues/{self.b['issue_iid']}/notes"
        body_sha = hashlib.sha256(note.encode()).hexdigest()
        intent = self.owned.get("trigger_intent")
        if intent:
            require(intent.get("body_sha256") == body_sha, "note input changed after the original trigger intent; preserve the pending event")
        if self.owned.get("note_id") is not None:
            require(self.owned.get("note_body_sha256") == body_sha, "note input differs from the recorded native event")
        # Lost-response retries only recover the same exact note, never repost.
        existing = [n for n in gitlab.pages(path) if marker in n.get("body", "")]
        if existing:
            require(intent or self.owned.get("note_id") is not None, "pre-existing marker note is not owned by this trigger operation")
            require(len(existing) == 1 and existing[0].get("body") == note + "\n" + marker
                    and existing[0].get("author", {}).get("id") == self.b["human_id"], "existing marker note differs; do not duplicate work")
            require(self.owned.get("note_id") is None or existing[0].get("id") == self.owned["note_id"], "recorded native note was replaced")
            result = existing[0]
        else:
            require(not intent and self.owned.get("note_id") is None, "unknown or missing recorded note; reconcile instead of reposting")
            self.record(trigger_intent={"body_sha256": body_sha})
            result = gitlab.call("POST", path, {"body": note + "\n" + marker})
        require(type(result.get("id")) is int and result["id"] > 0 and result.get("author", {}).get("id") == self.b["human_id"]
                and result.get("body") == note + "\n" + marker, "native note identity/body not verified")
        self.record(note_id=result["id"], note_body_sha256=body_sha, trigger_intent=None)
        return {"native_note_id": result["id"], "canary_passes": 0, "status": "submitted_observation_required"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "plan", "import-iam", "apply", "bind", "reconcile-bind", "install-hook", "reconcile-hook", "stop-hook", "trigger", "reconcile-state", "retire-cancelled-message"])
    parser.add_argument("--config", required=True)
    parser.add_argument("--artifacts", required=True)
    parser.add_argument("--stage", choices=["container", "full", "cleanup"], default="full")
    parser.add_argument("--reviewed-sha256")
    parser.add_argument("--note-file")
    parser.add_argument("--invocation-id")
    parser.add_argument("--command-id")
    args = parser.parse_args()
    try:
        lifecycle = Lifecycle(args.config, args.artifacts)
        if args.action == "prepare":
            result = lifecycle.prepare()
        elif args.action == "plan":
            result = lifecycle.plan(args.stage)
        elif args.action == "import-iam":
            result = lifecycle.import_iam(args.reviewed_sha256)
        elif args.action == "apply":
            result = lifecycle.apply(args.stage, args.reviewed_sha256)
        elif args.action == "bind":
            result = lifecycle.bind(args.reviewed_sha256)
        elif args.action == "reconcile-bind":
            result = lifecycle.reconcile_bind(args.reviewed_sha256)
        elif args.action == "reconcile-state":
            result = lifecycle.reconcile_state()
        elif args.action == "retire-cancelled-message":
            require(args.invocation_id and args.command_id, "--invocation-id and --command-id required")
            result = lifecycle.retire_cancelled_message(args.invocation_id, args.command_id)
        elif args.action == "trigger":
            require(args.note_file, "--note-file required")
            result = lifecycle.trigger(args.note_file)
        else:
            result = lifecycle.hook(args.action.removesuffix("-hook"))
        print(canonical(result or {"prepared": True}))
        return 0
    except Refused as error:
        print(f"REFUSED: {error}", file=sys.stderr)
        return 1
    except Exception:
        print("REFUSED: operation failed; inspect private state/ledger and reconcile before retry (provider details withheld)", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
