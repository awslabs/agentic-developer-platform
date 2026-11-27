from copy import deepcopy
import importlib.util
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dns_repair", ROOT / "scripts/repair-ingestion-dns.py")
repair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repair)


@pytest.fixture
def installed():
    template = (ROOT / "manifests/ingestion-networkpolicy.yaml").read_text()
    live = yaml.safe_load(template.replace("${NAMESPACE}", "agent-context").replace("${INGESTION_CLUSTER_DNS_CIDR}", "172.20.0.10/32"))
    live["spec"]["egress"][0]["to"].pop()
    live["spec"].pop("ingress")
    live["metadata"].update(uid="original-policy", resourceVersion="101")
    cluster = {"name": "adp-dev-eks-cluster", "arn": "arn:aws:eks:us-east-1:879318057152:cluster/adp-dev-eks-cluster", "status": "ACTIVE",
               "kubernetesNetworkConfig": {"ipFamily": "ipv4", "serviceIpv4Cidr": "172.20.0.0/16"}}
    return live, cluster


def test_only_adds_managed_dns_peer(installed):
    live, cluster = installed
    original = deepcopy(live)
    desired = repair.desired_policy(live, cluster)
    assert live == original
    assert desired["spec"]["egress"][0]["to"][-1] == {"ipBlock": {"cidr": "172.20.0.10/32"}}
    assert desired["spec"]["egress"][1:] == live["spec"]["egress"][1:]


@pytest.mark.parametrize("change", ["private_tls", "dns_port", "selector", "namespace", "already_installed"])
def test_refuses_unrelated_drift_or_replay(installed, change):
    live, cluster = installed
    if change == "private_tls":
        live["spec"]["egress"][-1]["to"][0]["ipBlock"]["except"].remove("10.0.0.0/8")
    elif change == "dns_port":
        live["spec"]["egress"][0]["ports"][0]["port"] = 5353
    elif change == "selector":
        live["spec"]["podSelector"]["matchLabels"] = {"app": "other"}
    elif change == "namespace":
        live["metadata"]["namespace"] = "other"
    else:
        live["spec"]["egress"][0]["to"].append({"ipBlock": {"cidr": "172.20.0.10/32"}})
    with pytest.raises(ValueError):
        repair.desired_policy(live, cluster)


@pytest.mark.parametrize("changed", [None, "source", "account", "cluster", "uid", "version", "workload", "extra"])
def test_current_plan_binding(installed, changed):
    live, cluster = installed
    source = "a" * 40
    workloads = {"Deployment/context-mcp": "digest"}
    plan = {"schema_version": "context-dns-repair/v1", "baseline_revision": "b" * 40,
            "build_revision": source, "account": "879318057152", "environment": "dev", "cluster_arn": cluster["arn"],
            "policy_uid": live["metadata"]["uid"], "policy_resource_version": live["metadata"]["resourceVersion"],
            "before_spec": deepcopy(live["spec"]), "after_spec": repair.desired_policy(live, cluster)["spec"], "workloads": deepcopy(workloads)}
    if changed == "source":
        source = "c" * 40
    elif changed == "account":
        plan["account"] = "111111111111"
    elif changed == "cluster":
        plan["cluster_arn"] += "-other"
    elif changed == "uid":
        live["metadata"]["uid"] = "replacement"
    elif changed == "version":
        live["metadata"]["resourceVersion"] = "102"
    elif changed == "workload":
        workloads["Deployment/context-mcp"] = "new-image"
    elif changed == "extra":
        plan["skip_checks"] = True
    if changed:
        with pytest.raises(ValueError):
            repair.validate_plan(plan, source, "879318057152", cluster, live, workloads)
    else:
        repair.validate_plan(plan, source, "879318057152", cluster, live, workloads)
