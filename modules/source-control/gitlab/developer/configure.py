#!/usr/bin/env python3
"""Register a Product developer using the existing authorized GitLab operator.

Run from reviewed source after the developer Terraform prerequisites. No IAM,
instance, runner or trust changes. Token values never enter output or tfstate.
Activate the webhook only after gateway/home-reconciler/worker deployment.
"""
import argparse
import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import boto3
import httpx
from botocore.exceptions import ClientError


def configure(config, output, activate=False):
    sdk = boto3.Session(region_name=config["region"])
    identity = sdk.client("sts").get_caller_identity()
    if identity["Account"] != config["account_id"]:
        raise RuntimeError("Target account mismatch")
    instance = config["instance"].rstrip("/")
    url = urlsplit(instance)
    if url.scheme != "https" or url.username or url.password or url.query or url.fragment:
        raise RuntimeError("Canonical HTTPS GitLab instance required")
    project_id = config["gitlab_project_id"]
    if type(project_id) is not int or project_id < 1:
        raise RuntimeError("Immutable project ID required")
    sm, ssm = sdk.client("secretsmanager"), sdk.client("ssm")
    admin = sm.get_secret_value(SecretId=f"adp/{config['environment']}/gitlab-admin-token")["SecretString"]
    token_name = f"adp/{config['environment']}/gitlab-developer/project-{project_id}"
    secret_arn = sm.describe_secret(SecretId=token_name)["ARN"]
    with httpx.Client(base_url=instance + "/api/v4/", headers={"PRIVATE-TOKEN": admin},
                      timeout=30, follow_redirects=False, trust_env=False) as client:
        def api(method, path, **kwargs):
            response = client.request(method, path, **kwargs)
            if response.status_code not in (200, 201, 204):
                raise RuntimeError(f"GitLab setup {method} failed (HTTP {response.status_code})")
            return response.json() if response.content else None
        project = api("GET", f"projects/{project_id}")
        if project["path_with_namespace"] != config["repository"] or project["namespace"]["id"] != config["group_id"] or project["visibility"] != "private":
            raise RuntimeError("GitLab Product repository identity mismatch")
        group = api("GET", f"groups/{config['group_id']}")
        if group.get("description") != f"ADP product {config['product_id']}":
            raise RuntimeError("GitLab Product ownership marker mismatch")
        record = None
        try:
            record = json.loads(sm.get_secret_value(SecretId=secret_arn)["SecretString"])
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
        if record:
            if (record.get("instance"), record.get("project_id"), record.get("product_id")) != (instance, project_id, config["product_id"]):
                raise RuntimeError("Existing developer credential belongs to another binding")
            if datetime.fromisoformat(record["expires_at"].replace("Z", "+00:00")) < datetime.now(UTC) + timedelta(days=1):
                raise RuntimeError("Existing project token needs reviewed rotation before activation")
        else:
            expiry = (datetime.now(UTC) + timedelta(days=30)).date().isoformat()
            created = api("POST", f"projects/{project_id}/access_tokens", json={
                "name": f"adp-product-developer-{config['product_id']}", "scopes": ["api", "write_repository"],
                "access_level": 30, "expires_at": expiry,
            })
            record = {"instance": instance, "project_id": project_id, "product_id": config["product_id"],
                      "access_level": 30, "user_id": created["user_id"], "token_id": created["id"],
                      "token": created["token"], "expires_at": expiry + "T00:00:00Z"}
            try:
                sm.put_secret_value(SecretId=secret_arn, SecretString=json.dumps(record))
            except Exception:
                api("DELETE", f"projects/{project_id}/access_tokens/{created['id']}")
                raise
        binding = {
            "source": "gitlab", "producer_role": config["producer_role"], "tenant_id": config["tenant_id"],
            "instance": instance, "project_id": project_id, "repo": config["repository"],
            "product_id": config["product_id"], "adp_project_id": config["adp_project_id"],
            "credential_secret_arn": secret_arn, "agent_user_id": record["user_id"], "personas": ["agent-codex-developer"],
        }
        parameter = f"/adp/{config['environment']}/gateway/model-root-bindings"
        current = ssm.get_parameter(Name=parameter)["Parameter"]
        bindings = json.loads(current["Value"])
        matches = [b for b in bindings if b.get("source") == "gitlab" and b.get("instance") == instance and b.get("project_id") == project_id]
        if len(matches) > 1 or matches and matches[0].get("product_id") != config["product_id"]:
            raise RuntimeError("Conflicting existing model root binding")
        # Re-running setup preserves the separately reviewed persona registration.
        # Persona changes use personas.py after the selected source is deployed.
        if matches:
            binding["personas"] = matches[0]["personas"]
            if matches[0].get("operations") is not None:
                binding["operations"] = matches[0]["operations"]
        desired = [b for b in bindings if b not in matches] + [binding]
        if desired != bindings:
            if ssm.get_parameter(Name=parameter)["Parameter"]["Version"] != current["Version"]:
                raise RuntimeError("Model root bindings changed concurrently; re-read before updating")
            ssm.put_parameter(Name=parameter, Type="String", Value=json.dumps(desired, sort_keys=True), Overwrite=True)
        output.mkdir(parents=True, exist_ok=True)
        (output / "gateway-model-root-bindings.json").write_text(json.dumps({"model_root_bindings": desired}, indent=2))
        if activate:
            function = sdk.client("lambda").get_function_configuration(FunctionName=config["webhook_function"])
            variables = function["Environment"]["Variables"]
            if variables.get("ADP_GITLAB_PROJECT_REGISTRY_ENABLED") != "true" or not variables.get("ADP_AGENT_CONTROL_ENDPOINT"):
                raise RuntimeError("Deploy protected webhook registry configuration before activation")
            webhook_secret = variables["GITLAB_WEBHOOK_SECRET_ARN"]
            old = sm.get_secret_value(SecretId=webhook_secret)["SecretString"]
            try:
                registry = json.loads(old)
            except ValueError:
                registry = {"version": 1, "legacy_token": old, "projects": []}
            if not isinstance(registry, dict) or registry.get("version") != 1:
                raise RuntimeError("Unsupported webhook registry; preserve existing registrations")
            registrations = [r for r in registry["projects"] if r["instance"] == instance and r["project_id"] == project_id]
            if len(registrations) > 1:
                raise RuntimeError("Duplicate webhook registration")
            registration = registrations[0] if registrations else {"instance": instance, "project_id": project_id, "token": secrets.token_urlsafe(40)}
            if not registrations:
                registry["projects"].append(registration)
                sm.put_secret_value(SecretId=webhook_secret, SecretString=json.dumps(registry))
            # Use only the exact reviewed HTTPS endpoint. Never an issue-supplied URL.
            hook_url = config["webhook_url"]
            if not hook_url.startswith("https://"):
                raise RuntimeError("HTTPS webhook endpoint required")
            hooks = api("GET", f"projects/{project_id}/hooks")
            existing = [h for h in hooks if h["url"] == hook_url]
            if len(existing) > 1:
                raise RuntimeError("Duplicate project webhook")
            fields = {"url": hook_url, "token": registration["token"], "issues_events": True, "note_events": True,
                      "push_events": False, "merge_requests_events": False, "enable_ssl_verification": True}
            api("PUT" if existing else "POST", f"projects/{project_id}/hooks" + (f"/{existing[0]['id']}" if existing else ""), json=fields)
        receipt = {"account": identity["Account"], "principal": identity["Arn"], "binding": binding,
                   "credential_expires_at": record["expires_at"], "webhook_activated": activate,
                   "configuration_sha256": hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()}
        (output / "registration-receipt.json").write_text(json.dumps(receipt, indent=2))
        return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--activate", action="store_true")
    args = parser.parse_args()
    try:
        result = configure(json.loads(args.config.read_text()), args.output, args.activate)
        print(json.dumps({"registered": True, "webhook_activated": result["webhook_activated"], "project_id": result["binding"]["project_id"]}))
    except Exception as error:
        # SDK/HTTP exception text can contain response data. Keep it private.
        print(f"GitLab developer configuration failed ({type(error).__name__})")
        raise SystemExit(1) from None
