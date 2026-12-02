#!/usr/bin/env python3
"""Plan/apply/verify namespace registration access for an existing Product role.

AWS access entries live in Terraform. Namespace/RBAC definitions are rendered
here and applied by the existing cluster owner, never by the Product role.
"""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from datetime import datetime

import boto3
from botocore.exceptions import ClientError

from connect import (
    Connection,
    Refused,
    digest,
    load_config,
    private_write,
    source_digest,
    write_json,
)

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1] / "infra" / "cluster-connectivity" / "access"
MANAGER = "superplane-existing-cluster-access"


def cluster_binding(cluster):
    created = cluster["createdAt"]
    if isinstance(created, str):
        created = datetime.fromisoformat(created.replace("Z", "+00:00"))
    return {
        **{k: cluster[k] for k in ("arn", "endpoint", "certificateAuthority")},
        "createdAt": created.isoformat(),
    }


def access_config(path, target_account):
    value = json.loads(path.read_text())
    required = {"namespace", "principal_arn", "operator_profile", "create_namespace"}
    if not required <= value.keys() or value.keys() - required - {
        "operator_role_arn",
        "kubernetes_operator_profile",
    }:
        raise Refused(
            "Access config requires namespace, principal_arn, operator_profile and create_namespace"
        )
    if not isinstance(value["namespace"], str) or not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", value["namespace"]
    ):
        raise Refused("Invalid namespace")
    if value["namespace"] in {
        "default",
        "kube-system",
        "kube-public",
        "kube-node-lease",
    }:
        raise Refused(
            "Select a dedicated application namespace, not a default/system namespace"
        )
    for key in ("principal_arn", "operator_role_arn"):
        if (key == "principal_arn" or value.get(key)) and (
            not isinstance(value.get(key), str)
            or not re.fullmatch(
                r"arn:aws:iam::" + target_account + r":role/[A-Za-z0-9+=,.@_/-]+",
                value[key],
            )
        ):
            raise Refused("Role must belong to the selected target account")
    if (
        not isinstance(value["operator_profile"], str)
        or not value["operator_profile"]
        or type(value["create_namespace"]) is not bool
    ):
        raise Refused(
            "Select an operator profile and explicit namespace creation preference"
        )
    if "kubernetes_operator_profile" in value and (
        not isinstance(value["kubernetes_operator_profile"], str)
        or not value["kubernetes_operator_profile"].strip()
    ):
        raise Refused("Select a nonempty Kubernetes operator profile")
    return value


def manifests(namespace, group):
    name = group + "-" + digest(namespace)[:8]
    labels = {
        "app.kubernetes.io/managed-by": MANAGER,
        "superplane.aws-e.io/access": group,
    }

    def obj(kind, name, **fields):
        api = "v1" if kind == "Namespace" else "rbac.authorization.k8s.io/v1"
        metadata = {"name": name, "labels": labels}
        if kind in {"Role", "RoleBinding"}:
            metadata["namespace"] = namespace
        return {"apiVersion": api, "kind": kind, "metadata": metadata, **fields}

    subject = [
        {"kind": "Group", "name": group, "apiGroup": "rbac.authorization.k8s.io"}
    ]
    return [
        obj("Namespace", namespace),
        obj(
            "ClusterRole",
            name,
            rules=[
                {
                    "apiGroups": [""],
                    "resources": ["namespaces"],
                    "resourceNames": [namespace],
                    "verbs": ["get"],
                }
            ],
        ),
        obj(
            "ClusterRoleBinding",
            name,
            subjects=subject,
            roleRef={
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": name,
            },
        ),
        obj(
            "Role",
            name,
            rules=[
                {
                    "apiGroups": [""],
                    "resources": ["pods"],
                    "verbs": ["get", "list", "watch"],
                },
                {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
            ],
        ),
        obj(
            "RoleBinding",
            name,
            subjects=subject,
            roleRef={
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "Role",
                "name": name,
            },
        ),
    ]


def checked_plan(plan):
    for item in plan.get("resource_changes", []):
        if item.get("mode") == "data":
            continue
        if item["address"] != "aws_eks_access_entry.product" or item["change"][
            "actions"
        ] not in (["create"], ["no-op"]):
            raise Refused(
                "Access plan changes an existing grant or unexpected resource; review ownership manually"
            )


class Access:
    def __init__(self, connection, access):
        self.link, self.a = connection, access
        self.c = connection.c
        # One entry/group per Product role and cluster, reusable across namespaces.
        self.group = (
            "adp-superplane-registration-"
            + digest(
                [
                    self.c["target"]["account_id"],
                    self.c["target"]["cluster"],
                    access["principal_arn"],
                ]
            )[:20]
        )
        self.directory = connection.root / "access"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.receipt = self.directory / ("review-" + access["namespace"] + ".json")

    def owner(self):
        session = boto3.Session(
            profile_name=self.a["operator_profile"], region_name=self.c["region"]
        )
        if self.a.get("operator_role_arn"):
            keys = session.client("sts").assume_role(
                RoleArn=self.a["operator_role_arn"],
                RoleSessionName="superplane-access-setup",
            )["Credentials"]
            session = boto3.Session(
                aws_access_key_id=keys["AccessKeyId"],
                aws_secret_access_key=keys["SecretAccessKey"],
                aws_session_token=keys["SessionToken"],
                region_name=self.c["region"],
            )
        if (
            session.client("sts").get_caller_identity()["Account"]
            != self.c["target"]["account_id"]
        ):
            raise Refused("Operator belongs to a different target account")
        cluster = session.client("eks").describe_cluster(
            name=self.c["target"]["cluster"]
        )["cluster"]
        if (
            cluster["status"] != "ACTIVE"
            or not cluster["resourcesVpcConfig"]["endpointPrivateAccess"]
        ):
            raise Refused("Target must be ACTIVE with private endpoint access")
        if cluster.get("accessConfig", {}).get("authenticationMode") not in {
            "API",
            "API_AND_CONFIG_MAP",
        }:
            raise Refused(
                "Cluster owner must enable EKS access-entry authentication first"
            )
        role = session.client("iam").get_role(
            RoleName=self.a["principal_arn"].rsplit("/", 1)[1]
        )["Role"]
        product = self.link.aws("target", "sts", "get-caller-identity")
        if (
            role["Arn"] != self.a["principal_arn"]
            or product["Account"] != self.c["target"]["account_id"]
            or product["UserId"].split(":")[0] != role["RoleId"]
        ):
            raise Refused(
                "Selected principal does not match the live Product connection"
            )
        selected = self.link.aws(
            "target", "eks", "describe-cluster", "--name", cluster["name"]
        )["cluster"]
        if cluster_binding(selected) != cluster_binding(cluster):
            raise Refused(
                "Product connection and operator did not observe the same cluster"
            )
        return session, cluster, role["RoleId"]

    def kubeconfig(self, cluster, product=False):
        profile = (
            self.link.target_profile
            if product
            else self.a.get("kubernetes_operator_profile", self.a["operator_profile"])
        )
        args = [
            "--profile",
            profile,
            "--region",
            self.c["region"],
            "eks",
            "get-token",
            "--cluster-name",
            cluster["name"],
        ]
        if (
            not product
            and "kubernetes_operator_profile" not in self.a
            and self.a.get("operator_role_arn")
        ):
            args += ["--role-arn", self.a["operator_role_arn"]]
        data = {
            "apiVersion": "v1",
            "kind": "Config",
            "current-context": "target",
            "clusters": [
                {
                    "name": "target",
                    "cluster": {
                        "server": cluster["endpoint"],
                        "certificate-authority-data": cluster["certificateAuthority"][
                            "data"
                        ],
                    },
                }
            ],
            "contexts": [
                {
                    "name": "target",
                    "context": {
                        "cluster": "target",
                        "user": "target",
                        "namespace": self.a["namespace"],
                    },
                }
            ],
            "users": [
                {
                    "name": "target",
                    "user": {
                        "exec": {
                            "apiVersion": "client.authentication.k8s.io/v1beta1",
                            "command": "aws",
                            "args": args,
                            "interactiveMode": "Never",
                        }
                    },
                }
            ],
        }
        path = self.directory / (
            "product.kubeconfig.json" if product else "owner.kubeconfig.json"
        )
        write_json(path, data)
        return path

    def kubectl(self, kubeconfig, *args, product=False):
        result = subprocess.run(
            [
                "kubectl",
                "--kubeconfig",
                str(kubeconfig),
                "--request-timeout=15s",
                *args,
            ],
            env=self.link.target_env if product else self.link.env,
            text=True,
            capture_output=True,
            timeout=90,
        )
        return result

    def objects(self):
        return manifests(self.a["namespace"], self.group)

    def binding(self, cluster, role_id):
        return {
            "connection": digest(self.c),
            "access": digest(self.a),
            "cluster": cluster_binding(cluster),
            "role_id": role_id,
            "manifests": self.objects(),
        }

    def plan(self):
        session, cluster, role_id = self.owner()
        self.link.verify_state_bucket()
        for path in SOURCE.glob("*.tf"):
            private_write(self.directory / path.name, path.read_text())
        private_write(
            self.directory / ".terraform.lock.hcl",
            (SOURCE.parent / ".terraform.lock.hcl").read_text(),
        )
        values = {
            "region": self.c["region"],
            "account_id": self.c["target"]["account_id"],
            "cluster_name": cluster["name"],
            "operator_profile": self.a["operator_profile"],
            "operator_role_arn": self.a.get("operator_role_arn"),
            "principal_arn": self.a["principal_arn"],
            "connection_name": self.c["name"],
            "kubernetes_group": self.group,
        }
        write_json(self.directory / "inputs.tfvars.json", values)
        state = self.c["state"]
        backend = {
            "bucket": state["bucket"],
            "key": f"{state.get('prefix', 'superplane').strip('/')}/existing-cluster-access/{digest([cluster['arn'], self.a['principal_arn']])[:24]}.tfstate",
            "region": state["region"],
            "profile": state["profile"],
            "allowed_account_ids": [state["account_id"]],
            "encrypt": True,
            "use_lockfile": True,
        }
        write_json(self.directory / "backend.json", backend)
        self.link.tf(
            self.directory,
            "init",
            "-input=false",
            "-reconfigure",
            "-backend-config=backend.json",
        )
        listed = subprocess.run(
            ["terraform", f"-chdir={self.directory}", "state", "list"],
            env=self.link.env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        if listed.returncode and "No state file was found" not in listed.stderr:
            raise Refused("Could not read existing access state")
        addresses = listed.stdout.splitlines()
        try:
            session.client("eks").describe_access_entry(
                clusterName=cluster["name"], principalArn=self.a["principal_arn"]
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
        else:
            if "aws_eks_access_entry.product" not in addresses:
                raise Refused(
                    "Access entry already exists outside this state; do not overwrite/import it automatically"
                )
        self.link.tf(
            self.directory,
            "plan",
            "-input=false",
            "-lock-timeout=60s",
            "-var-file=inputs.tfvars.json",
            "-out=reviewed.tfplan",
        )
        checked_plan(
            json.loads(
                self.link.tf(
                    self.directory, "show", "-json", "reviewed.tfplan", capture=True
                )
            )
        )
        binding = self.binding(cluster, role_id)
        write_json(
            self.directory / "rbac.json",
            {"apiVersion": "v1", "kind": "List", "items": binding["manifests"]},
        )
        write_json(
            self.receipt,
            {
                "binding": binding,
                "files": source_digest(self.directory),
                "plan_sha256": hashlib.sha256(
                    (self.directory / "reviewed.tfplan").read_bytes()
                ).hexdigest(),
            },
        )
        print(
            "Saved access-entry plan and rbac.json. Apply requires an existing Kubernetes administrator; no administrator grant is created by this script."
        )

    def preflight_kubernetes(self, kubeconfig):
        namespace = self.a["namespace"]
        result = self.kubectl(
            kubeconfig,
            "get",
            "namespace",
            namespace,
            "--ignore-not-found",
            "-o",
            "json",
        )
        if result.returncode:
            raise Refused(
                "Operator cannot read the target namespace. Check private connectivity and existing Kubernetes administrator access"
            )
        exists = bool(result.stdout.strip())
        if not exists and not self.a["create_namespace"]:
            raise Refused(
                "Namespace is absent; explicitly select create_namespace or an existing namespace"
            )
        for obj in self.objects()[1:]:
            args = [
                "get",
                obj["kind"],
                obj["metadata"]["name"],
                "--ignore-not-found",
                "-o",
                "json",
            ]
            if obj["metadata"].get("namespace"):
                args += ["-n", namespace]
            result = self.kubectl(kubeconfig, *args)
            if result.returncode:
                raise Refused("Operator cannot inspect existing RBAC objects")
            if result.stdout.strip():
                existing = json.loads(result.stdout)
                labels = existing.get("metadata", {}).get("labels", {})
                if any(
                    labels.get(k) != v for k, v in obj["metadata"]["labels"].items()
                ):
                    raise Refused(
                        "RBAC name is already owned by another installer; refusing to overwrite it"
                    )
        return exists

    def apply(self):
        receipt = json.loads(self.receipt.read_text())
        if (
            receipt["files"] != source_digest(self.directory)
            or receipt["plan_sha256"]
            != hashlib.sha256(
                (self.directory / "reviewed.tfplan").read_bytes()
            ).hexdigest()
        ):
            raise Refused("Saved plan/source changed; plan again")
        _, cluster, role_id = self.owner()
        if receipt["binding"] != self.binding(cluster, role_id):
            raise Refused(
                "Access configuration, Product role or cluster identity changed; plan again"
            )
        self.link.verify_state_bucket()
        owner = self.kubeconfig(cluster)
        exists = self.preflight_kubernetes(owner)
        self.link.tf(
            self.directory,
            "apply",
            "-input=false",
            "-lock-timeout=60s",
            "reviewed.tfplan",
        )
        # Preserve an existing namespace entirely. Never adopt or delete it.
        objects = self.objects()[1:] if exists else self.objects()
        path = self.directory / "apply-rbac.json"
        write_json(path, {"apiVersion": "v1", "kind": "List", "items": objects})
        result = self.kubectl(
            owner, "apply", "--server-side", "--field-manager", MANAGER, "-f", str(path)
        )
        if result.returncode:
            raise Refused(
                "RBAC apply failed; retain state and rerun plan/apply after resolving the owner's Kubernetes access or field conflict"
            )
        print(
            "Access entry and namespace reader installed. Run verify using the Product connection; IAM propagation can take time."
        )

    def verify(self):
        _, cluster, _ = self.owner()
        config = self.kubeconfig(cluster, product=True)
        result = self.kubectl(
            config, "get", "namespace", self.a["namespace"], "-o", "json", product=True
        )
        if result.returncode:
            raise Refused(
                "Product role cannot read the namespace; check EKS propagation and RBAC"
            )
        namespace = json.loads(result.stdout)
        if namespace.get("status", {}).get("phase") != "Active":
            raise Refused("Namespace is not Active")
        result = self.kubectl(
            config, "get", "pods", "-n", self.a["namespace"], "-o", "name", product=True
        )
        if result.returncode:
            raise Refused("Product role cannot list namespace pods")
        for verb, resource in [
            ("get", "secrets"),
            ("create", "pods"),
            ("create", "rolebindings"),
        ]:
            result = self.kubectl(
                config,
                "auth",
                "can-i",
                verb,
                resource,
                "-n",
                self.a["namespace"],
                product=True,
            )
            if result.stdout.strip() != "no" or result.returncode != 1:
                raise Refused(
                    "Product role has unexpected write/secret authority or its denial could not be verified"
                )
        for args in [("list", "namespaces"), ("get", "pods", "-n", "kube-system")]:
            result = self.kubectl(config, "auth", "can-i", *args, product=True)
            if result.stdout.strip() != "no" or result.returncode != 1:
                raise Refused(
                    "Product role has unexpected cluster/system-namespace authority or its denial could not be verified"
                )
        report = {
            "status": "passed",
            "namespace": self.a["namespace"],
            "namespace_uid": namespace["metadata"]["uid"],
            "principal_arn": self.a["principal_arn"],
            "scope": "namespace registration and pod/log reads; no execution, node or administrator grants",
        }
        write_json(
            self.directory / ("verified-" + self.a["namespace"] + ".json"), report
        )
        print(json.dumps(report, indent=2))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["plan", "apply", "verify"])
    parser.add_argument(
        "--config",
        required=True,
        type=Path,
        help="Existing networking connection configuration",
    )
    parser.add_argument("--access-config", required=True, type=Path)
    parser.add_argument(
        "--work-dir", required=True, type=Path, help="Reuse this private work directory"
    )
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    if args.command == "apply" and not args.yes:
        parser.error("Review the saved plan/RBAC and pass --yes to apply")
    try:
        config = load_config(args.config)
        if not config["target"].get("connection_id"):
            raise Refused(
                "Use the existing Product connection, not an operator profile as the application principal"
            )
        value = access_config(args.access_config, config["target"]["account_id"])
        link = Connection(config, args.work_dir)
        with (link.root / "access.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            getattr(Access(link, value), args.command)()
    except (
        Refused,
        OSError,
        ValueError,
        KeyError,
        ClientError,
        subprocess.TimeoutExpired,
    ) as error:
        # SDK/Kubernetes responses can contain credentials or private metadata.
        print(
            "Access setup stopped: "
            + (str(error) if isinstance(error, Refused) else type(error).__name__),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
