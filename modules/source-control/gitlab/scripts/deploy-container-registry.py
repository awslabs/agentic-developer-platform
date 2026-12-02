#!/usr/bin/env python3
"""Enable the existing managed GitLab registry without re-bootstrap or new credentials.

Requires the original module's retained complete Terraform inputs. Both complete
original-backend plans are generated every invocation and must pass the narrow
maintenance guards before any apply or host reconfiguration. Legacy state is
adopted only when its full plan proves zero managed-resource changes.
"""
import argparse
import base64
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

SCRIPT = Path(__file__).resolve()
spec = importlib.util.spec_from_file_location("gitlab_installer", SCRIPT.with_name("deploy-gitlab.py"))
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)
require = deploy.require


def retained_backend(value, *, account, environment, region, module):
    require(isinstance(value, dict) and not (value.keys() - {"bucket", "key", "region", "encrypt", "use_lockfile", "dynamodb_table"}),
            "Retain only the original backend identity and lock configuration")
    require(value.get("bucket") == f"adp-terraform-state-{account}"
            and value.get("key") == f"{environment}/modules/{module}/terraform.tfstate"
            and value.get("region") == region and value.get("encrypt") is True,
            "Registry maintenance must use the exact original encrypted backend")
    require(value.get("use_lockfile") in (None, True)
            and value.get("dynamodb_table") in (None, "adp-terraform-locks")
            and (value.get("use_lockfile") is True or value.get("dynamodb_table") == "adp-terraform-locks"),
            "Registry maintenance cannot disable or replace original state locking")
    return value


def selected_inputs(value, *, environment, region, domain, previous):
    require(isinstance(value, dict), "Retained inputs must be an object")
    require(value.get("environment") == environment and value.get("aws_region") == region
            and value.get("cloudfront_domain") == domain, "Retained GitLab target differs from original backend")
    require(value.get("gitlab_package_version") and value.get("backup_enabled") is True,
            "Retain the exact installed package and existing backup selection")
    for key, item in previous.items():
        require(key in {"container_registry_enabled", "container_registry_domain"} or value.get(key) == item,
                f"Retained GitLab input differs from original release configuration: {key}")
    deploy.validate_config({key: item for key, item in value.items() if key in deploy.CONFIG_KEYS}, environment, region)
    return {**value, "container_registry_enabled": True}


def guard_gitlab(document):
    deploy.guard_plan(document)
    require(not deploy.changed_resources(document),
            "Registry maintenance requires a complete zero-resource-change GitLab plan; reconcile retained inputs first")


def guard_endpoint(document):
    deploy.guard_plan(document)
    require(not deploy.changed_resources(document), "Registry maintenance cannot change the existing native endpoint")


def endpoint_binding(descriptor, distribution, *, canonical_url, endpoint_url, origin_dns, origin_id):
    require(descriptor == {"version": 1, "canonical_url": canonical_url, "endpoint_url": endpoint_url,
                           "distribution_id": distribution["Id"], "origin_id": origin_id, "origin_path": "/gitlab"},
            "Native endpoint descriptor differs from original state and Product source identity")
    config = distribution["DistributionConfig"]
    origins = config.get("Origins", {}).get("Items", [])
    behavior = config["DefaultCacheBehavior"]
    require(distribution.get("Status") == "Deployed" and "https://" + distribution["DomainName"] == endpoint_url
            and config.get("Enabled") is True and len(origins) == 1
            and origins[0].get("Id") == "gitlab" and origins[0].get("DomainName") == origin_dns
            and origins[0].get("OriginPath") == "/gitlab"
            and origins[0].get("VpcOriginConfig", {}).get("VpcOriginId") == origin_id,
            "Existing native endpoint is not the original deployed GitLab origin")
    require(behavior.get("TargetOriginId") == "gitlab" and behavior.get("ViewerProtocolPolicy") == "https-only"
            and behavior.get("CachePolicyId") == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
            and behavior.get("OriginRequestPolicyId") == "216adef6-5c7f-47e4-b989-5492eafa07d3"
            and behavior.get("Compress") is False
            and set(behavior.get("AllowedMethods", {}).get("Items", [])) == {"DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"}
            and not config.get("CacheBehaviors", {}).get("Quantity")
            and not config.get("CustomErrorResponses", {}).get("Quantity")
            and not config.get("Aliases", {}).get("Quantity")
            and not behavior.get("FunctionAssociations", {}).get("Quantity")
            and not behavior.get("LambdaFunctionAssociations", {}).get("Quantity")
            and not behavior.get("ResponseHeadersPolicyId")
            and not behavior.get("TrustedSigners", {}).get("Enabled")
            and not behavior.get("TrustedKeyGroups", {}).get("Enabled"),
            "Native endpoint authentication, root routing or response contract differs")
    return {"distribution_id": distribution["Id"], "endpoint_url": endpoint_url,
            "origin_id": origin_id, "origin_path": "/gitlab", "status": "verified"}


def host_script(action, variables, *, plan=None):
    """SSM plan runs from memory and writes no host configuration or artifact."""
    code = base64.b64encode(SCRIPT.with_name("configure-container-registry.py").read_bytes()).decode()
    template = (deploy.MODULE / "infra/templates/container_registry.rb.tpl").read_text()
    backup = (deploy.MODULE / "infra/templates/backup_script.sh.tpl").read_text()
    payload = base64.b64encode(json.dumps({"action": action, "template": template, "backup_template": backup, **variables, "plan": plan}).encode()).decode()
    return """#!/bin/bash
set -euo pipefail
umask 077
python3 - <<'ADP_REGISTRY'
import base64,json
from pathlib import Path
namespace={'__name__':'adp_registry_maintenance'}
exec(compile(base64.b64decode('%s'), 'configure-container-registry.py', 'exec'), namespace)
request=json.loads(base64.b64decode('%s'))
try:
 if request['action']=='plan':
  result=namespace['plan'](Path('/'),request['template'],request['portal_url'],request['version'],request['backup_template'],request['backup_bucket'],request['registry_url'])
 elif request['action']=='apply':
  result=namespace['apply'](Path('/'),request['template'],request['plan'],request['backup_template'])
 else:
  result=namespace['verify'](request['portal_url'],request['environment'],request['region'],request['repository'],request['registry_url'])
 print(json.dumps(result))
except Exception as error:
 print(json.dumps({'status':'failed','reason':str(error) if isinstance(error,ValueError) else type(error).__name__}))
 raise SystemExit(1) from None
ADP_REGISTRY
""" % (code, payload)


class RegistryInstaller(deploy.Installer):
    def discover_registry(self):
        caller = self.client("sts").get_caller_identity()
        self.account = caller["Account"]
        require(self.account == self.args.account, "Caller differs from the confirmed target account")
        self.principal = caller["Arn"]
        self.bucket = f"adp-terraform-state-{self.account}"
        self.source = self.command(["git", "rev-parse", "HEAD"], cwd=deploy.ROOT, label="source").strip()
        self.receipt.update(scope="container-registry-maintenance", account_id=self.account, principal_arn=self.principal,
                            source_sha=self.source, retained_inputs_sha256=deploy.digest(self.args.retained_inputs))
        self.existing = self.read_state(f"{self.args.env}/modules/gitlab/terraform.tfstate", "gitlab")
        gateway = self.read_state(f"{self.args.env}/modules/gateway/terraform.tfstate", "gateway")
        self.endpoint_state = self.read_state(f"{self.args.env}/modules/gitlab-integration-endpoint/terraform.tfstate", "integration-endpoint")
        self.instance = deploy.state_output(self.existing, "instance_id")
        self.domain = deploy.state_output(gateway, "frontend_cloudfront_domain")
        if not self.domain:
            self.domain = deploy.state_output(gateway, "frontend_cloudfront_domain_name")
        require(re.fullmatch(r"i-[a-f0-9]+", self.instance or "") and re.fullmatch(r"[a-z0-9]+\.cloudfront\.net", self.domain or ""),
                "Original state lacks the existing instance and portal binding")
        self.portal_url = "https://" + self.domain
        self.registry_url = deploy.state_output(self.endpoint_state, "endpoint_url")
        require(re.fullmatch(r"https://[a-z0-9]+\.cloudfront\.net", self.registry_url or ""), "Original native endpoint URL is invalid")
        self.variables = selected_inputs(json.loads(self.args.retained_inputs.read_text()), environment=self.args.env,
                                        region=self.args.region, domain=self.domain,
                                        previous=deploy.state_output(self.existing, "release_configuration", {}))
        self.variables["container_registry_domain"] = urlsplit(self.registry_url).hostname
        self.endpoint_inputs = json.loads(self.args.endpoint_inputs.read_text())
        require(self.endpoint_inputs.get("account_id") == self.account and self.endpoint_inputs.get("environment") == self.args.env
                and self.endpoint_inputs.get("aws_region") == self.args.region
                and self.endpoint_inputs.get("canonical_gitlab_url") == self.portal_url + "/gitlab"
                and self.endpoint_inputs.get("gitlab_alb_dns") == deploy.state_output(self.existing, "alb_dns_name"),
                "Retained native endpoint inputs differ from original hosting identity")
        self.verify_endpoint_binding()
        instances = self.client("ec2").describe_instances(InstanceIds=[self.instance])["Reservations"]
        live = [item for reservation in instances for item in reservation["Instances"]]
        require(len(live) == 1 and live[0]["State"]["Name"] == "running"
                and {tag["Key"]: tag["Value"] for tag in live[0].get("Tags", [])}.get("Module") == "gitlab"
                and {tag["Key"]: tag["Value"] for tag in live[0].get("Tags", [])}.get("Environment") == self.args.env,
                "Original GitLab host identity or health differs")
        require(live[0]["InstanceType"] == self.variables["instance_type"], "Retained host size differs from live")
        self.host_variables = dict(portal_url=self.portal_url, registry_url=self.registry_url, version=self.variables["gitlab_package_version"],
                                   environment=self.args.env, region=self.args.region, repository=self.args.repository,
                                   backup_bucket=deploy.state_output(self.existing, "backup_bucket_name"))
        deploy.private_json(self.work / "gitlab.tfvars.json", self.variables)
        self.receipt["legacy_retained_inputs"] = not bool(deploy.state_output(self.existing, "release_configuration", {}))
        self.record("target-readback", {"status": "passed", "instance_id": self.instance})

    def verify_endpoint_binding(self):
        endpoint_id = deploy.state_output(self.endpoint_state, "distribution_id")
        live_endpoint = self.client("cloudfront").get_distribution(Id=endpoint_id)["Distribution"]
        descriptor = json.loads(self.client("ssm").get_parameter(Name=f"/adp/{self.args.env}/gitlab/integration-endpoint")["Parameter"]["Value"])
        binding = endpoint_binding(descriptor, live_endpoint, canonical_url=self.portal_url + "/gitlab", endpoint_url=self.registry_url,
                                   origin_dns=self.endpoint_inputs["gitlab_alb_dns"], origin_id=self.endpoint_inputs["gitlab_vpc_origin_id"])
        vpc_origin = self.client("cloudfront").get_vpc_origin(Id=binding["origin_id"])["VpcOrigin"]
        require(vpc_origin["Status"] == "Deployed" and vpc_origin["VpcOriginEndpointConfig"]["Arn"] == deploy.state_output(self.existing, "alb_arn"),
                "Native endpoint VPC origin differs from original ALB")
        deploy.private_json(self.work / "native-endpoint-binding.json", binding)

    def plan_original(self, module, inputs):
        root = deploy.MODULE / "integration-endpoint/infra" if module == "gitlab-integration-endpoint" else deploy.MODULE / "infra"
        backend = self.work / (module + "-backend.tfvars")
        source_backend = self.args.endpoint_backend if module == "gitlab-integration-endpoint" else self.args.gitlab_backend
        original = retained_backend(json.loads(source_backend.read_text()), account=self.account, environment=self.args.env,
                                    region=self.args.region, module=module)
        backend.write_text("\n".join(f"{key} = {json.dumps(value)}" for key, value in original.items()) + "\n")
        backend.chmod(0o600)
        self.terraform(root, ["init", "-input=false", "-reconfigure", f"-backend-config={backend}"], module + "-init")
        plan = self.work / (module + ".tfplan")
        self.terraform(root, ["plan", "-input=false", f"-var-file={inputs}", f"-out={plan}"], module + "-plan")
        plan.chmod(0o600)
        document = json.loads(self.terraform(root, ["show", "-json", plan], module + "-plan-json"))
        deploy.private_json(self.work / (module + ".plan.json"), document)
        (guard_endpoint if module == "gitlab-integration-endpoint" else guard_gitlab)(document)
        self.record(module + "-plan", {"status": "passed", "plan_sha256": deploy.digest(plan),
                                      "resource_changes": len(deploy.changed_resources(document))})
        return root, plan


    def host(self, action, selected=None):
        result = self.host_command(host_script(action, self.host_variables, plan=selected), "registry-" + action, timeout=900)
        # Only safe structured output from the maintained helper is retained.
        value = json.loads(result["StandardOutputContent"])
        deploy.private_json(self.work / ("registry-host-" + action + ".json"), value)
        return value

    def run(self):
        with (self.work / "registry-installer.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.discover_registry()
            gitlab = self.plan_original("gitlab", self.work / "gitlab.tfvars.json")
            endpoint = self.plan_original("gitlab-integration-endpoint", self.args.endpoint_inputs)
            selected = self.host("plan")
            self.record("host-plan", {"status": "passed", "change_required": selected["change_required"]})
            if self.args.plan_only:
                self.receipt["status"] = "planned"
            else:
                # Both plans were generated and guarded in this invocation. No
                # saved external plan, broad bootstrap or worker pass is used.
                for module, (root, plan) in (("gitlab", gitlab), ("gitlab-integration-endpoint", endpoint)):
                    require(deploy.digest(plan) == self.receipt["stages"][module + "-plan"]["plan_sha256"], "Fresh plan changed")
                    self.terraform(root, ["apply", "-input=false", "-auto-approve", plan], module + "-apply")
                # Stop if endpoint ownership/routing changed while Terraform
                # reconciled outputs; host reconfiguration still has not run.
                self.verify_endpoint_binding()
                self.host("apply", selected)
                self.record("registry-health", self.host("verify"))
                self.receipt["status"] = "complete"
            deploy.private_json(self.work / "registry-maintenance.json", self.receipt)
            print("Registry " + self.receipt["status"] + ": " + str(self.work / "registry-maintenance.json"), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--env", default="dev", choices=["dev", "test", "prod"])
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--retained-inputs", type=Path, required=True)
    parser.add_argument("--gitlab-backend", type=Path, required=True, help="Retained original backend JSON, including its actual locking mode")
    parser.add_argument("--endpoint-backend", type=Path, required=True, help="Retained original native integration endpoint backend JSON")
    parser.add_argument("--endpoint-inputs", type=Path, required=True, help="Retained original native integration endpoint Terraform inputs")
    parser.add_argument("--repository", required=True, help="Existing repository path for authenticated read verification")
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args(argv)
    installer = None
    try:
        os.umask(0o077)
        deploy.static_preflight({}, args.env, args.region)
        require(re.fullmatch(r"\d{12}", args.account), "An exact confirmed account is required")
        installer = RegistryInstaller(args, {})
        installer.run()
        return 0
    except Exception as error:
        if installer:
            installer.receipt.update(status="failed", error_type=type(error).__name__)
            deploy.private_json(installer.work / "registry-maintenance.json", installer.receipt)
        print("Registry maintenance failed: " + (str(error) if isinstance(error, deploy.InstallError) else type(error).__name__), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
