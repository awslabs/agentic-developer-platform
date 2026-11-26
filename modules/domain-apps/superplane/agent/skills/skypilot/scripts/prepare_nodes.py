#!/usr/bin/env python3
"""Prepare original hybrid nodes through the registered brokered kubeconfig.

Consumes execution API receipts; never launches capacity or constructs workloads.
Run inside adp-cred assume --exec for the registered AWS connection.
"""

import argparse
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys

CAPACITY = "superplane.ai/capacity"


class Refused(ValueError):
    """A safe, fixed diagnostic without provider output or input values."""


def require(value, message):
    if not value:
        raise Refused(message)


def executions(values):
    result, identities = [], set()
    for value in values:
        value = value.get("detail", value) if isinstance(value, dict) else value
        require(isinstance(value, dict), "Use an original execution API response")
        require(
            all(
                isinstance(value.get(k), str) and value[k]
                for k in ("deployment_id", "operation_id", "cluster_name")
            )
            and re.fullmatch(
                r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?",
                value["cluster_name"],
            ),
            "Execution identity or capacity name is unavailable",
        )
        require(value["operation_id"] not in identities, "Duplicate original execution")
        identities.add(value["operation_id"])
        target = value.get("target", {})
        match = re.fullmatch(
            r"arn:(aws(?:-[a-z]+)?):eks:([a-z0-9-]+):([0-9]{12}):cluster/([A-Za-z0-9_-]+)",
            target.get("cluster_arn", ""),
        )
        role = re.fullmatch(
            r"arn:(aws(?:-[a-z]+)?):iam::([0-9]{12}):role/(.+)",
            target.get("role_arn", ""),
        )
        require(
            match
            and role
            and (match[1], match[3]) == (role[1], role[2])
            and target.get("region") == match[2]
            and target.get("endpoint", "").startswith("https://"),
            "Registered cluster and role binding is unavailable",
        )
        require(
            isinstance(value.get("nodes"), list), "Execution node receipts unavailable"
        )
        if result:
            require(
                target == result[0]["target"],
                "Prepare separate registered targets separately",
            )
        result.append(value)
    require(result, "Provide at least one original execution response")
    return result


def identity(target, caller, config):
    parts = target["cluster_arn"].split(":", 5)
    partition, account = parts[1], parts[4]
    role_name = target["role_arn"].rsplit("/", 1)[1]
    require(
        caller.get("Account") == account
        and isinstance(caller.get("Arn"), str)
        and caller["Arn"].startswith(
            f"arn:{partition}:sts::{account}:assumed-role/{role_name}/"
        ),
        "STS caller differs from the registered role; use its adp-cred broker connection",
    )
    clusters, users = config.get("clusters", []), config.get("users", [])
    require(
        len(clusters) == 1
        and clusters[0].get("cluster", {}).get("server", "").rstrip("/")
        == target["endpoint"].rstrip("/"),
        "Kubeconfig target differs from the registered cluster",
    )
    # The brokered environment must actually supply kubectl's AWS credentials.
    # A static token or an exec profile/role override could silently use another
    # principal even though the separate STS check above succeeded.
    require(
        len(users) == 1 and set(users[0].get("user", {})) == {"exec"},
        "Use the registered AWS exec kubeconfig",
    )
    execute = users[0]["user"]["exec"]
    args = execute.get("args", [])
    require(
        Path(execute.get("command", "")).name == "aws"
        and isinstance(args, list)
        and all(isinstance(a, str) for a in args)
        and not execute.get("env"),
        "Kubeconfig must use the current brokered AWS environment",
    )
    expected = {
        "--region": parts[3],
        "--cluster-name": parts[5].removeprefix("cluster/"),
        "--output": "json",
    }
    position, flags = 0, {}
    while position < len(args):
        if args[position : position + 2] == ["eks", "get-token"]:
            require("command" not in flags, "Ambiguous kubeconfig exec command")
            flags["command"] = True
            position += 2
        else:
            require(
                position + 1 < len(args)
                and args[position] in expected
                and args[position] not in flags,
                "Kubeconfig exec overrides the registered broker binding",
            )
            flags[args[position]] = args[position + 1]
            position += 2
    require(
        flags.get("command") and all(flags.get(k) == v for k, v in expected.items()),
        "Kubeconfig exec target differs from registration",
    )


def csr_helper():
    path = Path(__file__).with_name("approve_serving_csr.py")
    spec = importlib.util.spec_from_file_location("superplane_serving_csr", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def evidence(receipt, target):
    parts = target["cluster_arn"].split(":", 5)
    name = receipt.get("managed_instance_id")
    require(
        name == receipt.get("name") and isinstance(name, str),
        "Original managed node identity is unavailable",
    )
    require(
        receipt.get("provider_id")
        == f"eks-hybrid:///{parts[3]}/{parts[5].removeprefix('cluster/')}/{name}",
        "Original node provider ID differs from registration",
    )
    return {
        "node_name": name,
        "managed_instance_id": name,
        "node_uid": receipt.get("uid"),
        "provider_id": receipt.get("provider_id"),
        "advertised_ip": receipt.get("gateway_vpc_ip"),
    }


def prepare(values, kube, *, apply=False, serving=None):
    serving = serving or csr_helper()
    prepared, seen = [], set()
    for value in values:
        for receipt in value["nodes"]:
            original = evidence(receipt, value["target"])
            name = original["node_name"]
            require(
                name not in seen,
                "One managed node appears in multiple execution receipts",
            )
            seen.add(name)
            node = kube("get", "node", name, "-o", "json")
            serving.validate_node(node, original)
            labels = node["metadata"].get("labels", {})
            require(isinstance(labels, dict), "Original Node labels are invalid")
            current = labels.get(CAPACITY)
            require(
                current in {None, value["cluster_name"]},
                "Original Node already belongs to another capacity name",
            )
            changed = current is None
            if changed and apply:
                patch = [
                    {
                        "op": "test",
                        "path": "/metadata/uid",
                        "value": original["node_uid"],
                    },
                    {
                        "op": "test",
                        "path": "/spec/providerID",
                        "value": original["provider_id"],
                    },
                    {
                        "op": "test",
                        "path": "/metadata/resourceVersion",
                        "value": node["metadata"]["resourceVersion"],
                    },
                ]
                if "labels" not in node["metadata"]:
                    patch.append(
                        {
                            "op": "add",
                            "path": "/metadata/labels",
                            "value": {CAPACITY: value["cluster_name"]},
                        }
                    )
                else:
                    patch.append(
                        {
                            "op": "add",
                            "path": "/metadata/labels/superplane.ai~1capacity",
                            "value": value["cluster_name"],
                        }
                    )
                node = kube(
                    "patch",
                    "node",
                    name,
                    "--type=json",
                    "-p",
                    json.dumps(patch),
                    "-o",
                    "json",
                )
                serving.validate_node(node, original)
                require(
                    node["metadata"].get("labels", {}).get(CAPACITY)
                    == value["cluster_name"],
                    "Capacity label readback differs",
                )
            listing = kube("get", "csr", "-o", "json")
            require(
                isinstance(listing.get("items"), list)
                and not listing.get("metadata", {}).get("continue"),
                "Serving CSR inventory is incomplete",
            )
            approvals = []
            for csr in listing["items"]:
                spec, status = csr.get("spec", {}), csr.get("status", {})
                if (
                    spec.get("signerName") != serving.SIGNER
                    or spec.get("username") != "system:node:" + name
                    or status.get("certificate")
                    or status.get("conditions")
                ):
                    continue
                approvals.append(
                    serving.run(kube, original, csr["metadata"]["name"], execute=apply)
                )
            prepared.append(
                {
                    "operation_id": value["operation_id"],
                    "node": name,
                    "node_uid": original["node_uid"],
                    "capacity": value["cluster_name"],
                    "label_applied": apply and changed,
                    "serving_csrs": approvals,
                }
            )
    return {
        "applied": apply,
        "nodes": prepared,
        "awaiting_node_receipts": [v["operation_id"] for v in values if not v["nodes"]],
        "execution_observation_required": True,
    }


def command(args):
    result = subprocess.run(
        args, capture_output=True, text=True, timeout=30, check=False
    )
    if result.returncode:
        reason = next(
            (
                v
                for v in ("AccessDenied", "Forbidden", "Unauthorized", "NotFound")
                if v.lower() in result.stderr.lower()
            ),
            "command failed",
        )
        raise Refused(
            f"{Path(args[0]).name}: {reason} (exit {result.returncode}); inspect the registered connection"
        )
    return json.loads(result.stdout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preflight", "prepare"))
    parser.add_argument("--execution-file", action="append", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply original capacity labels and validated serving approvals",
    )
    args = parser.parse_args(argv)
    try:
        require(args.action == "prepare" or not args.apply, "Preflight is read-only")
        values = executions(
            [json.loads(path.read_text()) for path in args.execution_file]
        )

        def kube(*parts, data=None):
            if data is None:
                return command(["kubectl", "--context", args.context, *parts])
            result = subprocess.run(
                ["kubectl", "--context", args.context, *parts],
                input=json.dumps(data),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            require(
                result.returncode == 0,
                "Registered serving CSR update failed; inspect its current status",
            )
            return json.loads(result.stdout)

        identity(
            values[0]["target"],
            command(["aws", "sts", "get-caller-identity", "--output", "json"]),
            kube("config", "view", "--minify", "-o", "json"),
        )
        # Prove the brokered exec credential reaches the target API before launch.
        kube("get", "--raw", "/api/v1/nodes?limit=1")
        result = (
            {"registered_identity_verified": True}
            if args.action == "preflight"
            else prepare(values, kube, apply=args.apply)
        )
        print(json.dumps(result))
    except Refused as error:
        print("Node preparation refused: " + str(error), file=sys.stderr)
        return 1
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
        subprocess.TimeoutExpired,
    ):
        # Never print provider command output, kubeconfig or environment values.
        print(
            "Node preparation refused: verify original receipts, registered broker identity and current node/CSR binding.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
