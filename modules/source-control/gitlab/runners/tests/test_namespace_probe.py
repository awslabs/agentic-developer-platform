import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import namespace_probe as probe


def config():
    return {"schema_version": 1, "account_id": "123456789012", "region": "us-east-1",
            "cluster_name": "adp-dev-eks-cluster",
            "role_arn": "arn:aws:iam::123456789012:role/adp-dev-gitlab-trusted-deployment",
            "run_id": "4ed14edc-f4c3-4e42-b0e7-bc61466ab27f", "parent_group_id": "41",
            "product_group_ids": ["40"], "fixture_group_ids": ["42", "43"]}


def environment(c):
    return {"ACCOUNT_ID": c["account_id"], "AWS_REGION": c["region"], "EXPECTED_ROLE": c["role_arn"],
            "QUALIFICATION_RUN_ID": c["run_id"], "PROBE_CONFIG_SHA256": probe.digest(c), "SOURCE_REVISION": "a" * 40}


@pytest.mark.parametrize("change", [
    {"account_id": "987654321098"}, {"region": "us-west-2"}, {"cluster_name": "other-cluster"},
    {"role_arn": "arn:aws:iam::123456789012:role/admin"}, {"run_id": "new-run"},
    {"fixture_group_ids": ["40", "42"]}, {"fixture_group_ids": ["41", "42"]},
    {"fixture_group_ids": ["*", "43"]}, {"fixture_group_ids": ["42", "42"]},
    {"fixture_group_ids": ["42", "43", "44"]}, {"product_group_ids": []},
])
def test_only_reviewed_identity_and_disjoint_groups_are_accepted(change):
    c = config()
    probe.validate(c, environment(c))
    changed = {**c, **change}
    with pytest.raises(ValueError):
        probe.validate(changed, environment(c))


def provider(c, *, failure=None):
    calls = []

    def run(args):
        calls.append(args)
        if args[:3] == ["aws", "sts", "get-caller-identity"]:
            role = c["role_arn"].split("/")[-1] if failure != "identity" else "different-role"
            data = {"Account": c["account_id"], "Arn": f"arn:aws:sts::{c['account_id']}:assumed-role/{role}/deploy-1-1"}
        elif args[:3] == ["aws", "eks", "list-associated-access-policies"]:
            data = {"associatedAccessPolicies": [{
                "policyArn": "arn:aws:eks::aws:cluster-access-policy/AmazonEKSAdminPolicy",
                "accessScope": {"type": "namespace", "namespaces": ["gitlab-runner-40", "gitlab-runner-42", "gitlab-runner-43"]}}]}
            if failure == "scope":
                data["associatedAccessPolicies"][0]["accessScope"]["type"] = "cluster"
        elif args[:3] == ["aws", "eks", "update-kubeconfig"]:
            return subprocess.CompletedProcess(args, 0, "Updated context", "")
        else:
            assert args[0] == "kubectl" and "get" in args and "--request-timeout=20s" in args
            namespace = args[args.index("-n") + 1]
            if namespace == "kube-system":
                error = 'Error from server (Forbidden): pods is forbidden: User "test" cannot list resource "pods" in namespace "kube-system"'
                if failure == "network":
                    error = "Unable to connect to the server: i/o timeout"
                if failure == "unauthenticated":
                    error = "You must be logged in to the server (Unauthorized)"
                return subprocess.CompletedProcess(args, 0 if failure == "outside_allowed" else 1, "", error)
            if failure == "read":
                return subprocess.CompletedProcess(args, 1, "", "sensitive provider failure body")
            if "serviceaccount" in args:
                data = {"metadata": {"name": "gitlab-runner", "namespace": namespace, "annotations": {
                    "eks.amazonaws.com/role-arn": f"arn:aws:iam::{c['account_id']}:role/adp-dev-gitlab-runner-{namespace.split('-')[-1]}"}}}
                if failure == "service_account":
                    data["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] = "wrong-role"
            else:
                assert "pods" in args
                data = {"items": []}
        return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

    return run, calls


def test_real_read_sequence_requires_exact_identity_and_retains_only_redacted_observations(tmp_path):
    c = config()
    run, calls = provider(c)
    receipt = probe.verify(c, tmp_path, run=run)
    assert receipt["runtime_mutation"] is False and receipt["outside_access_forbidden"] is True
    assert {r["namespace"] for r in receipt["namespaces"]} == {"gitlab-runner-40", "gitlab-runner-42", "gitlab-runner-43"}
    assert all(r["service_account_read"] and r["pods_listed"] for r in receipt["namespaces"])
    assert "123456789012" not in json.dumps(receipt) and "arn:aws:" not in json.dumps(receipt)
    assert len(calls) == 10
    assert all("get" in args for args in calls if args[0] == "kubectl")


@pytest.mark.parametrize("failure", ["identity", "scope", "read", "service_account", "network", "unauthenticated", "outside_allowed"])
def test_provider_mismatch_or_transport_failure_never_establishes_access(tmp_path, failure):
    run, calls = provider(config(), failure=failure)
    with pytest.raises(ValueError):
        probe.verify(config(), tmp_path, run=run)
    if failure in {"identity", "scope"}:
        assert not any(args[0] == "kubectl" for args in calls)


def test_probe_workflow_is_manual_protected_and_has_no_runtime_apply():
    repo = Path(__file__).resolve().parents[5]
    document = yaml.load((repo / ".github/workflows/gitlab-runners-namespace-check.yml").read_text(), Loader=yaml.BaseLoader)
    assert set(document["on"]) == {"workflow_dispatch"}
    job = document["jobs"]["verify"]
    assert job["if"] == "github.ref == 'refs/heads/main'" and job["environment"] == "${{ needs.target.outputs.environment }}" and job["needs"] == "target"
    steps = job["steps"]
    auth = next(i for i, row in enumerate(steps) if row.get("uses") == "./.github/actions/trusted-deployment")
    assert "namespace_probe.py validate" in steps[auth - 1]["run"]
    assert "namespace_probe.py verify" in steps[auth + 1]["run"]
    assert steps[auth]["with"]["role_arn"] == "${{ needs.target.outputs.role_arn }}"
    assert steps[auth]["with"]["duration_seconds"] == "900"
    assert 'test "$DISPATCH_REVISION" = "$SOURCE_REVISION"' in steps[0]["run"]
    assert all("terraform" not in s.get("run", "") and "apply" not in s.get("run", "") for s in steps)
