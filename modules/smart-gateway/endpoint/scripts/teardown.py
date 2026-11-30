#!/usr/bin/env python3
"""Prepare/apply original-owner Smart Endpoint retirement before core teardown."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

import yaml

APP = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[4]
POOL = "smart-gateway-von-gpu"
NAMESPACE = "smart-gateway"
RECONCILER = "smart-endpoint-reconciler"
REPOS = ("smart-gateway-von", RECONCILER)
TF_OWNERS = {"aws_cloudwatch_log_group.image_build", "aws_codebuild_project.image_build",
             "aws_ecr_repository.von", "aws_ecr_repository.reconciler", "aws_ecr_lifecycle_policy.von",
             "aws_ecr_lifecycle_policy.reconciler", "aws_iam_role.image_build", "aws_iam_role.reconciler",
             "aws_iam_role_policy.image_build", "aws_iam_role_policy.reconciler_database",
             "kubernetes_manifest.von_node_class", "kubernetes_manifest.von_node_pool"}
DELETE_ORDER = (("Deployment", "adp-gateway", RECONCILER),
                ("Deployment", NAMESPACE, "von"),
                ("RoleBinding", NAMESPACE, RECONCILER), ("Role", NAMESPACE, RECONCILER),
                ("ServiceAccount", "adp-gateway", RECONCILER),
                ("Service", NAMESPACE, "von"), ("NetworkPolicy", NAMESPACE, "von-classifier-ingress"),
                ("Namespace", "", NAMESPACE))
PLURALS = {"Deployment": "deployments", "RoleBinding": "rolebindings", "Role": "roles",
           "ServiceAccount": "serviceaccounts", "Service": "services", "NetworkPolicy": "networkpolicies",
           "Namespace": "namespaces"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def engine():
    spec = importlib.util.spec_from_file_location("smart_teardown_shared", ROOT / "platform/scripts/teardown.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_digest(directory):
    result = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_file() and ".terraform" not in path.relative_to(directory).parts:
            result.update(str(path.relative_to(directory)).encode() + b"\0" + path.read_bytes())
    return result.hexdigest()


def key(obj):
    meta = obj.get("metadata", {})
    return obj.get("kind"), meta.get("namespace", ""), meta.get("name")


def signature(obj):
    """Ignore changing status, but bind the exact runtime spec and IRSA annotation."""
    meta = obj["metadata"]
    return dict({k: obj[k] for k in ("apiVersion", "kind", "spec", "rules", "subjects", "roleRef") if k in obj},
                metadata={"name": meta["name"], "namespace": meta.get("namespace", ""), "uid": meta["uid"],
                          "labels": meta.get("labels", {}),
                          "role_arn": meta.get("annotations", {}).get("eks.amazonaws.com/role-arn")})


def subset(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and subset(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(subset(a, b) for a, b in zip(expected, actual))
    return expected == actual


def node_manifest(obj):
    # The EKS API returns this integral Quantity as a JSON number; the original
    # Terraform manifest encodes it as "1". Normalize only that proven field.
    result = copy.deepcopy(obj)
    if result.get("kind") == "NodePool":
        limits = result.get("spec", {}).get("limits", {})
        value = limits.get("nvidia.com/gpu")
        if isinstance(value, int) and not isinstance(value, bool):
            limits["nvidia.com/gpu"] = str(value)
    return result


def runtime_manifest(obj):
    result = copy.deepcopy(obj)
    # Pod resource Quantities use strings in the API even when YAML used an
    # integer. Keep every other field and every different GPU quantity strict.
    for container in result.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []):
        for field in ("requests", "limits"):
            quantities = container.get("resources", {}).get(field, {})
            value = quantities.get("nvidia.com/gpu")
            if isinstance(value, int) and not isinstance(value, bool):
                quantities["nvidia.com/gpu"] = str(value)
    return result


def canonical(directory):
    objects = [obj for path in sorted(directory.glob("*.yaml")) for obj in yaml.safe_load_all(path.read_text()) if obj]
    require({key(o) for o in objects} == set(DELETE_ORDER) and len(objects) == len(DELETE_ORDER),
            "Canonical runtime object set changed; review retirement support")
    return objects


def validate_runtime(expected, actual, registry, role_arn):
    require(key(expected) == key(actual) and actual["metadata"].get("uid") and actual["metadata"].get("resourceVersion"),
            "Runtime identity is missing or differs")
    template = json.dumps(expected)
    if expected["kind"] == "Deployment":
        containers = actual["spec"]["template"]["spec"]["containers"]
        require(len(containers) == 1, "Runtime contains an unknown container")
        repo = "smart-gateway-von" if expected["metadata"]["name"] == "von" else RECONCILER
        image = containers[0].get("image", "")
        require(re.fullmatch(re.escape(registry + "/" + repo) + r"@sha256:[0-9a-f]{64}", image),
                "Runtime image is not bound to the state-owned repository")
        for placeholder in ("REPLACE_WITH_SMART_GATEWAY_VON_IMAGE", "REPLACE_WITH_SMART_ENDPOINT_RECONCILER_IMAGE"):
            template = template.replace(placeholder, image)
        replicas = actual["spec"].get("replicas", 1)
        require(replicas == 0 if repo == "smart-gateway-von" else replicas in (0, 1),
                "Disable the Smart Endpoint and settle capacity before retirement")
    candidate = json.loads(template.replace("REPLACE_WITH_RECONCILER_ROLE_ARN", role_arn))
    if candidate["kind"] == "Deployment":
        candidate["spec"].pop("replicas", None)
    require(subset(runtime_manifest(candidate), runtime_manifest(actual)),
            "Runtime differs from the canonical source: " + "/".join(key(actual)))


def owned_closure(objects, roots):
    owned = set(roots)
    parents = {"ReplicaSet": ("apps/v1", "Deployment"), "Pod": ("v1", "ReplicaSet"),
               "EndpointSlice": ("discovery.k8s.io/v1", "Service"),
               "PolicyEndpoint": ("networking.k8s.aws/v1alpha1", "NetworkPolicy")}
    while True:
        new = {o["metadata"]["uid"] for o in objects
               if o["kind"] in parents and o.get("apiVersion") == parents[o["kind"]][0]
               and any(r.get("uid") in owned and r.get("controller")
               and r.get("kind") == parents[o["kind"]][1] for r in o["metadata"].get("ownerReferences", []))}
        if new <= owned:
            return owned
        owned.update(new)


def check_namespace(objects, records, ca):
    roots = {r["metadata"]["uid"] for r in records if r["metadata"].get("namespace") == NAMESPACE}
    owned = owned_closure(objects, roots)
    services = {r["metadata"]["name"] for r in records if r["kind"] == "Service"}
    for obj in objects:
        meta, kind = obj["metadata"], obj["kind"]
        if kind == "Event":
            continue
        if meta["uid"] in owned:
            if kind == "PolicyEndpoint":
                policies = [p for p in records if p["kind"] == "NetworkPolicy"
                            and any(o.get("uid") == p["metadata"]["uid"] for o in meta.get("ownerReferences", []))]
                require(len(policies) == 1 and obj.get("spec", {}).get("policyRef") == {
                    "name": policies[0]["metadata"]["name"], "namespace": NAMESPACE}
                    and obj.get("spec", {}).get("podSelector") == policies[0]["spec"]["podSelector"],
                    "Generated PolicyEndpoint differs from its state-bound NetworkPolicy")
            continue
        if kind == "ServiceAccount" and meta["name"] == "default" and not obj.get("secrets") and not meta.get("annotations"):
            continue
        if kind == "ConfigMap" and meta["name"] == "kube-root-ca.crt" and obj.get("data") == {"ca.crt": ca}:
            continue
        if kind == "Endpoints" and meta["name"] in services and not obj.get("subsets"):
            continue
        raise ValueError("Unknown Smart Endpoint namespace resource: " + kind + "/" + meta["name"])


def workload_spec(obj):
    spec = obj.get("spec", {})
    if obj["kind"] == "Pod":
        return spec
    if obj["kind"] == "CronJob":
        return spec.get("jobTemplate", {}).get("spec", {}).get("template", {}).get("spec", {})
    return spec.get("template", {}).get("spec", {})


def check_workload_consumers(objects, records, registry):
    owned = owned_closure(objects, {o["metadata"]["uid"] for o in records if o["kind"] == "Deployment"})
    for obj in objects:
        if obj["metadata"]["uid"] in owned:
            continue
        spec = workload_spec(obj)
        images = [c.get("image", "") for field in ("containers", "initContainers", "ephemeralContainers") for c in spec.get(field, [])]
        image_user = any(image.startswith(registry + "/" + repo + delimiter)
                         for image in images for repo in REPOS for delimiter in (":", "@"))
        role_user = obj["metadata"].get("namespace") == "adp-gateway" and spec.get("serviceAccountName") == RECONCILER
        node_user = POOL in json.dumps({k: spec.get(k) for k in ("nodeSelector", "affinity")})
        gpu_user = spec.get("nodeSelector", {}).get("karpenter.sh/nodepool") in (None, POOL) and any(
            c.get("resources", {}).get(field, {}).get("nvidia.com/gpu") not in (None, 0, "0")
            for c in spec.get("containers", []) for field in ("requests", "limits"))
        require(not (image_user or role_user or node_user or gpu_user),
                "Unknown runtime image, service-account or node consumer: " + "/".join(key(obj)))


def validate_plan(shared, plan, state, declarations):
    original = {a: (kind, attrs) for a, kind, attrs in shared.instances(state)}
    require(set(original) <= declarations and set(original) <= TF_OWNERS, "Original state contains unfamiliar resources")
    rows = shared.deletions(plan)
    for row in rows:
        address = row["address"]
        require(address in original, "Plan deletes an unrecorded resource")
        kind, before = original[address]
        require(row["type"] == kind, "Planned resource type changed")
        actual = row["change"]["before"]
        for field in ("id", "arn", "name", "role", "unique_id", "tags_all", "permissions_boundary", "assume_role_policy", "policy"):
            if field in before:
                left, right = before[field], actual.get(field)
                if field in ("policy", "assume_role_policy") and left and right:
                    left, right = json.loads(left), json.loads(right)
                require(left == right, "Planned ownership changed: " + address + "." + field)
        if kind == "kubernetes_manifest":
            manifest = before["manifest"].get("value", before["manifest"])
            require(node_manifest(manifest) == node_manifest(actual.get("manifest", {})),
                    "Planned Kubernetes manifest differs from original state")
    return rows


class Retirement:
    def __init__(self, args):
        self.args, self.directory, self.shared = args, Path(args.output_dir).resolve(), engine()
        self.bucket = "adp-terraform-state-" + args.account
        self.state_key = f"{args.environment}/modules/smart-gateway-endpoint/terraform.tfstate"
        self.registry = f"{args.account}.dkr.ecr.{args.region}.amazonaws.com"
        self.role = f"arn:aws:iam::{args.account}:role/adp-{args.environment}-smart-endpoint-reconciler"
        self.module = self.directory / "source/infra"

    def kube(self, *args):
        return self.shared.command(["kubectl", "--kubeconfig", self.args.kubeconfig, "--request-timeout=30s", *args])

    def get(self, kind, namespace, name):
        args = ["get", kind, name, "--ignore-not-found", "-o", "json"]
        return json.loads(self.kube(*args, *(["-n", namespace] if namespace else [])) or "{}")

    def tf(self, label, *args):
        result = subprocess.run(["terraform", *map(str, args)], cwd=self.module, text=True, capture_output=True)
        (self.directory / (label + ".log")).write_text(result.stdout + result.stderr)
        require(result.returncode == 0, "Terraform failed; inspect private " + label + ".log")
        return result.stdout

    def bind(self, state, values):
        require(values.get("aws_account_id") == self.args.account and values.get("environment") == self.args.environment
                and values.get("aws_region") == self.args.region and values.get("state_bucket") == self.bucket,
                "Original inputs target another account, region, environment or backend")
        cluster = self.shared.aws("eks", "describe-cluster", "--name", values["cluster_name"])["cluster"]
        platform_path = self.directory / "platform.tfstate"
        self.shared.aws("s3api", "get-object", "--bucket", self.bucket, "--key", self.args.environment + "/platform/terraform.tfstate",
                        "--expected-bucket-owner", self.args.account, str(platform_path))
        clusters = [a for _, k, a in self.shared.instances(json.loads(platform_path.read_text())) if k == "aws_eks_cluster"]
        require(len(clusters) == 1 and cluster["arn"] == clusters[0]["arn"] and cluster["arn"].split(":")[4] == self.args.account,
                "Cluster differs from the original platform owner")
        config = json.loads(self.kube("config", "view", "--minify", "--raw", "-o", "json"))["clusters"][0]["cluster"]
        require(config.get("server") == cluster["endpoint"] and config.get("certificate-authority-data") == cluster["certificateAuthority"]["data"]
                and not config.get("insecure-skip-tls-verify"), "Kubeconfig does not address the state-owned cluster")
        import base64
        self.ca = base64.b64decode(cluster["certificateAuthority"]["data"]).decode()
        self.cluster = cluster["name"]
        require(values["oidc_issuer_url"] == cluster["identity"]["oidc"]["issuer"]
                and values["oidc_provider_arn"] == f"arn:aws:iam::{self.args.account}:oidc-provider/" + values["oidc_issuer_url"].removeprefix("https://"),
                "OIDC inputs do not address the state-owned cluster")
        names = {"aws_ecr_repository.von": "smart-gateway-von", "aws_ecr_repository.reconciler": RECONCILER,
                 "aws_iam_role.reconciler": f"adp-{self.args.environment}-smart-endpoint-reconciler",
                 "aws_iam_role.image_build": f"adp-{self.args.environment}-smart-endpoint-image-build",
                 "aws_codebuild_project.image_build": f"adp-{self.args.environment}-smart-endpoint-image-build",
                 "aws_cloudwatch_log_group.image_build": f"/aws/codebuild/adp-{self.args.environment}-smart-endpoint-image-build",
                 "aws_iam_role_policy.image_build": "image-publish", "aws_iam_role_policy.reconciler_database": "database-connection"}
        for address, kind, attrs in self.shared.instances(state):
            if address in names:
                require(attrs.get("name") == names[address], "State resource name differs from canonical owner")
            if kind.startswith("aws_") and attrs.get("arn"):
                require(attrs["arn"].split(":")[4] == self.args.account, "State owns another account's resource")
            if kind == "aws_iam_role":
                require(attrs["arn"] == f"arn:aws:iam::{self.args.account}:role/" + names[address], "State role ARN differs from canonical owner")
            if kind == "aws_iam_role_policy":
                owner = names["aws_iam_role.reconciler" if address.endswith("reconciler_database") else "aws_iam_role.image_build"]
                require(attrs["role"] == owner and attrs["id"] == owner + ":" + attrs["name"], "Inline policy belongs to another role")
            if kind == "aws_ecr_lifecycle_policy":
                require(attrs["repository"] == ("smart-gateway-von" if address.endswith(".von") else RECONCILER),
                        "Lifecycle policy belongs to another image repository")
            if kind == "aws_codebuild_project":
                require(attrs["service_role"] == f"arn:aws:iam::{self.args.account}:role/" + names["aws_iam_role.image_build"],
                        "Image project belongs to another role")
            if kind == "kubernetes_manifest":
                obj = attrs["manifest"].get("value", attrs["manifest"])
                require(obj["metadata"]["name"] == POOL, "State owns an unfamiliar node resource")
                if obj["kind"] == "NodeClass":
                    require(obj["spec"]["role"] == values["node_role_name"]
                            and obj["spec"]["subnetSelectorTerms"] == [{"id": x} for x in values["subnet_ids"]]
                            and obj["spec"]["securityGroupSelectorTerms"] == [{"id": x} for x in values["security_group_ids"]],
                            "NodeClass inputs differ from original state")
                live = self.get(obj["kind"], "", POOL)
                require(not live or subset(node_manifest(obj), node_manifest(live)), "Live node resource differs from original state")

    def consumers(self, state, records):
        require(self.shared.aws("eks", "list-clusters")["clusters"] == [self.cluster],
                "Another EKS cluster requires independent image-consumer review")
        require(not self.shared.aws("ecs", "list-clusters")["clusterArns"],
                "ECS image consumers require independent review")
        pools = json.loads(self.kube("get", "nodepools.karpenter.sh", "-o", "json"))["items"]
        require(all(p["metadata"]["name"] == POOL or p["spec"]["template"]["spec"].get("nodeClassRef", {}).get("name") != POOL for p in pools),
                "NodeClass has another NodePool consumer")
        claims = json.loads(self.kube("get", "nodeclaims.karpenter.sh", "-o", "json"))["items"]
        require(not any(c.get("spec", {}).get("nodeClassRef", {}).get("name") == POOL
                        or c["metadata"].get("labels", {}).get("karpenter.sh/nodepool") == POOL for c in claims), "GPU NodeClaims remain")
        nodes = json.loads(self.kube("get", "nodes", "-o", "json"))["items"]
        require(not any(POOL in (n["metadata"].get("labels", {}).get("karpenter.sh/nodepool"),
                                n["metadata"].get("labels", {}).get("eks.amazonaws.com/nodeclass")) for n in nodes), "GPU nodes remain")
        workloads = json.loads(self.kube("get", "deployments,replicasets,statefulsets,daemonsets,jobs,cronjobs,replicationcontrollers,pods",
                                        "-A", "-o", "json"))["items"]
        check_workload_consumers(workloads, records, self.registry)
        role_rows = {a["arn"]: a for _, kind, a in self.shared.instances(state) if kind == "aws_iam_role"}
        accounts = json.loads(self.kube("get", "serviceaccounts", "-A", "-o", "json"))["items"]
        require(all(o["metadata"].get("annotations", {}).get("eks.amazonaws.com/role-arn") not in role_rows
                    or key(o) == ("ServiceAccount", "adp-gateway", RECONCILER) for o in accounts),
                "Runtime role has another annotated service-account consumer")
        for arn, attrs in role_rows.items():
            live = self.shared.aws("iam", "get-role", "--role-name", attrs["name"], absent=("NoSuchEntity",))
            if live is None:
                continue
            role = live["Role"]
            require(role["RoleId"] == attrs["unique_id"] and role["AssumeRolePolicyDocument"] == json.loads(attrs["assume_role_policy"])
                    and role.get("PermissionsBoundary", {}).get("PermissionsBoundaryArn") == (attrs.get("permissions_boundary") or None),
                    "Runtime role identity, trust or boundary changed")
            policies = {a["name"] for _, k, a in self.shared.instances(state) if k == "aws_iam_role_policy" and a["role"] == attrs["name"]}
            require(set(self.shared.aws("iam", "list-role-policies", "--role-name", attrs["name"])["PolicyNames"]) <= policies
                    and not self.shared.aws("iam", "list-attached-role-policies", "--role-name", attrs["name"])["AttachedPolicies"]
                    and not self.shared.aws("iam", "list-instance-profiles-for-role", "--role-name", attrs["name"])["InstanceProfiles"],
                    "Runtime role has unknown policies or instance profiles")
        projects = {a["name"] for _, k, a in self.shared.instances(state) if k == "aws_codebuild_project"}
        names = self.shared.aws("codebuild", "list-projects")["projects"]
        for offset in range(0, len(names), 100):
            for project in self.shared.aws("codebuild", "batch-get-projects", "--names", *names[offset:offset + 100])["projects"]:
                require(project["name"] in projects or project["serviceRole"] not in role_rows,
                        "Runtime role has another CodeBuild consumer")
                require(project["name"] in projects or not any(project.get("environment", {}).get("image", "").startswith(self.registry + "/" + repo)
                                                              for repo in REPOS), "Image has another CodeBuild consumer")
                if project["name"] in projects:
                    ids = self.shared.aws("codebuild", "list-builds-for-project", "--project-name", project["name"])["ids"]
                    for start in range(0, len(ids), 100):
                        builds = self.shared.aws("codebuild", "batch-get-builds", "--ids", *ids[start:start + 100])
                        require(not builds.get("buildsNotFound") and all(b["buildStatus"] != "IN_PROGRESS" for b in builds["builds"]),
                                "Image build is active or unresolved")
        for function in self.shared.aws("lambda", "list-functions")["Functions"]:
            if function.get("PackageType") == "Image":
                code = self.shared.aws("lambda", "get-function", "--function-name", function["FunctionArn"])["Code"]
                require(not any(code.get("ImageUri", "").startswith(self.registry + "/" + repo) for repo in REPOS),
                        "Image has a retained Lambda consumer")
        for _, kind, attrs in self.shared.instances(state):
            if kind == "aws_ecr_repository":
                require(attrs["name"] in REPOS and self.shared.aws("ecr", "get-repository-policy", "--registry-id", self.args.account,
                        "--repository-name", attrs["name"], absent=("RepositoryPolicyNotFoundException", "RepositoryNotFoundException")) is None,
                        "Image repository has an external access policy")

    def retained(self):
        namespace = self.get("Namespace", "", "adp-gateway")
        gateway = self.get("Deployment", "adp-gateway", "bedrockgateway")
        require(namespace and gateway, "Retained gateway identity is unavailable")
        return {"namespace_uid": namespace["metadata"]["uid"], "gateway": signature(gateway)}

    def runtime(self, expected):
        records = []
        for obj in expected:
            current = self.get(*key(obj))
            if current:
                validate_runtime(obj, current, self.registry, self.role)
                records.append(current)
        if self.get("Namespace", "", NAMESPACE):
            check_namespace(self.namespace_objects(), records, self.ca)
        return records

    def namespace_objects(self):
        resources = sorted(set(self.kube("api-resources", "--verbs=list,delete", "--namespaced=true", "-o", "name").split()))
        def read(resource):
            return json.loads(self.kube("get", resource, "-n", NAMESPACE, "-o", "json"))["items"]
        with ThreadPoolExecutor(max_workers=6) as pool:
            return [o for result in pool.map(read, resources) for o in result]

    def delete_runtime(self, recorded):
        original = {key(r): r for r in recorded}
        for identity in DELETE_ORDER:
            current = self.get(*identity)
            if not current:
                continue
            require(identity in original and signature(current) == signature(original[identity]), "Runtime changed since reviewed proposal")
            if current["kind"] == "Namespace":
                check_namespace(self.namespace_objects(), list(original.values()), self.ca)
            meta = current["metadata"]
            api = current["apiVersion"]
            path = "/api/v1" if api == "v1" else "/apis/" + api
            path += ("/namespaces/" + meta["namespace"] if meta.get("namespace") else "")
            path += "/" + PLURALS[current["kind"]] + "/" + meta["name"]
            options = {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                       "preconditions": {"uid": meta["uid"], "resourceVersion": meta["resourceVersion"]}}
            request = self.directory / ("delete-" + current["kind"] + "-" + meta["name"] + ".json")
            self.shared.write_json(request, options)
            self.kube("delete", "--raw", path, "-f", str(request))
            deadline = time.monotonic() + 300
            while self.get(*identity):
                require(time.monotonic() < deadline, "Runtime deletion is still pending; state and finalizers were preserved")
                time.sleep(2)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("account", "region", "environment", "variables", "kubeconfig", "output-dir"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    require(re.fullmatch(r"[0-9]{12}", args.account) and re.fullmatch(r"[a-z][a-z0-9-]{0,19}", args.environment), "Invalid target")
    require(not any(k.startswith("TF_CLI_ARGS") for k in os.environ), "Unset implicit Terraform arguments")
    os.umask(0o077)
    os.environ.update(AWS_REGION=args.region, AWS_DEFAULT_REGION=args.region)
    op = Retirement(args)
    require(op.shared.aws("sts", "get-caller-identity")["Account"] == args.account, "AWS account differs")
    values = json.loads(Path(args.variables).read_text())
    target = dict(account=args.account, region=args.region, environment=args.environment, state_key=op.state_key,
                  engine_sha256=digest(Path(__file__)), shared_sha256=op.shared.ENGINE_SHA256)
    if not args.apply:
        require(not op.directory.exists(), "Use a new private proposal directory")
        op.directory.mkdir(parents=True, mode=0o700)
        for part in ("infra", "k8s"):
            shutil.copytree(APP / part, op.directory / "source" / part,
                            ignore=shutil.ignore_patterns(".terraform", "*.tfstate*", "*.tfplan", "*.tfvars*", "*override.tf*"))
        op.shared.write_json(op.directory / "inputs.json", values)
        op.shared.write_json(op.directory / "backend.json", dict(bucket=op.bucket, key=op.state_key, region=args.region,
                            encrypt=True, dynamodb_table="adp-terraform-locks"))
        op.tf("init", "init", "-input=false", "-reconfigure", "-backend-config=" + str(op.directory / "backend.json"))
    require(op.directory.is_dir(), "Prepare an original-owner proposal first")
    lock = op.directory / "running.lock"
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    try:
        expected = canonical(op.directory / "source/k8s")
        declarations = {kind + "." + name for path in op.module.glob("*.tf")
                        for kind, name in re.findall(r'resource\s+"([a-z0-9_]+)"\s+"([a-z0-9_]+)"', path.read_text())}
        require(declarations == TF_OWNERS, "Canonical infrastructure owner set changed; review retirement support")
        state = json.loads(op.tf("state", "state", "pull"))
        require(list(op.shared.instances(state)), "Owner state is empty; no new deletion is authorized by this proposal")
        require({a for a, _, _ in op.shared.instances(state)} <= declarations, "Original state contains unknown resources")
        op.bind(state, values)
        records = op.runtime(expected)
        op.consumers(state, records)
        plan_path = op.directory / "destroy.tfplan"
        review_path = op.directory / "review.json"
        if not args.apply:
            op.shared.write_json(op.directory / "before.tfstate", state)
            op.shared.write_json(op.directory / "runtime.json", records)
            op.shared.write_json(op.directory / "retained.json", op.retained())
            op.tf("plan", "plan", "-destroy", "-input=false", "-lock-timeout=60s",
                  "-var-file=" + str(op.directory / "inputs.json"), "-out=" + str(plan_path))
            plan = json.loads(op.tf("show", "show", "-json", plan_path))
            rows = validate_plan(op.shared, plan, state, declarations)
            op.shared.write_json(op.directory / "destroy.json", plan)
            op.shared.write_json(review_path, dict(target, lineage=state["lineage"], serial=state["serial"],
                plan_sha256=digest(plan_path), source_sha256=source_digest(op.directory / "source"),
                inputs_sha256=digest(op.directory / "inputs.json"), runtime_sha256=digest(op.directory / "runtime.json"),
                retained_sha256=digest(op.directory / "retained.json"),
                deletions=[r["address"] for r in rows]))
            print(f"Prepared {len(rows)} original-owner deletes and {len(records)} runtime objects; review private proposal")
            return
        review = json.loads(review_path.read_text())
        require(all(review.get(k) == v for k, v in target.items()) and state["lineage"] == review["lineage"] and state["serial"] == review["serial"],
                "Reviewed target/source/state changed; prepare a fresh proposal")
        require(review["source_sha256"] == source_digest(op.directory / "source") and review["plan_sha256"] == digest(plan_path)
                and review["inputs_sha256"] == digest(op.directory / "inputs.json") and values == json.loads((op.directory / "inputs.json").read_text())
                and review["runtime_sha256"] == digest(op.directory / "runtime.json"), "Reviewed proposal changed")
        require(review["retained_sha256"] == digest(op.directory / "retained.json")
                and op.retained() == json.loads((op.directory / "retained.json").read_text()), "Retained gateway changed since review")
        backend = json.loads((op.module / ".terraform/terraform.tfstate").read_text())["backend"]
        require(backend["type"] == "s3" and backend["config"]["bucket"] == op.bucket and backend["config"]["key"] == op.state_key
                and backend["config"]["region"] == args.region, "Original backend binding changed")
        plan = json.loads(op.tf("apply-show", "show", "-json", plan_path))
        require(plan == json.loads((op.directory / "destroy.json").read_text()), "Reviewed plan rendering changed")
        rows = validate_plan(op.shared, plan, state, declarations)
        original = json.loads((op.directory / "runtime.json").read_text())
        before = {key(o): signature(o) for o in original}
        require(all(key(o) in before and signature(o) == before[key(o)] for o in records), "Runtime changed since review")
        op.shared.write_json(op.directory / "execution.json", dict(target, status="retiring-runtime"))
        op.delete_runtime(original)
        op.consumers(state, [])
        for row in rows:
            if row["type"] == "aws_ecr_repository":
                op.shared.empty_repository(row["change"]["before"]["name"], args.account)
        op.shared.write_json(op.directory / "execution.json", dict(target, status="applying-original-state"))
        op.tf("apply", "apply", "-input=false", "-lock-timeout=60s", plan_path)
        after = json.loads(op.tf("after", "state", "pull"))
        op.shared.write_json(op.directory / "after.tfstate", after)
        require(after["lineage"] == state["lineage"] and not list(op.shared.instances(after)), "Original state is not empty after apply")
        require(not op.get("NodePool", "", POOL) and not op.get("NodeClass", "", POOL), "GPU resource remains after apply")
        for _, kind, attrs in op.shared.instances(state):
            if kind == "aws_iam_role":
                require(op.shared.aws("iam", "get-role", "--role-name", attrs["name"], absent=("NoSuchEntity",)) is None, "Runtime role remains")
            if kind == "aws_codebuild_project":
                require(not op.shared.aws("codebuild", "batch-get-projects", "--names", attrs["name"])["projects"], "Image build project remains")
            if kind == "aws_cloudwatch_log_group":
                groups = op.shared.aws("logs", "describe-log-groups", "--log-group-name-prefix", attrs["name"])["logGroups"]
                require(all(g["logGroupName"] != attrs["name"] for g in groups), "Image build log group remains")
        verifier = op.shared.Run(ROOT, args.account, args.region, args.environment)
        verifier.directory = op.directory
        verifier.record_deletions("smart-endpoint", rows)
        verifier.verify("smart-endpoint")
        require(op.retained() == json.loads((op.directory / "retained.json").read_text()), "Retained gateway configuration changed")
        op.shared.write_json(op.directory / "execution.json", dict(target, status="complete", lineage=after["lineage"], serial=after["serial"]))
        print("Smart Endpoint runtime and original Terraform resources retired; private evidence retained")
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
