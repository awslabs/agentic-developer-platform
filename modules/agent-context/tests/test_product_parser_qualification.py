from copy import deepcopy
import json
from pathlib import Path
import runpy

import pytest

ROOT = Path(__file__).resolve().parents[3]
qualification = runpy.run_path(
    str(ROOT / "modules/agent-context/scripts/product-parser-qualification.py")
)
gateway = runpy.run_path(
    str(ROOT / "modules/agent-context/scripts/product-context-gateway.py")
)


def fixture():
    image = (
        "123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-dev-agent-context-ingestion@sha256:"
        + "a" * 64
    )
    release = {
        "components": {"ingestion": {"image": image, "source_revision": "b" * 40}},
        "schema_heads": {"gateway": ["head"]},
    }
    live = {
        "policy": {
            "metadata": {"name": "deny-all", "uid": "policy"},
            "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]},
        },
        "nodeclass": {
            "metadata": {"uid": "nodeclass"},
            "spec": {
                "networkPolicy": "DefaultDeny",
                "advancedCompute": {"kubelet": {"podPidsLimit": 128}},
            },
        },
        "nodepool": {
            "metadata": {"uid": "nodepool"},
            "spec": {
                "template": {
                    "metadata": {"labels": {"adp.io/product-parser": "isolated-v1"}},
                    "spec": {"nodeClassRef": {"name": "adp-dev-agent-context-parser"}},
                }
            },
        },
    }
    receipt = {
        "schema_version": "product-parser-qualification/v1",
        "status": "qualified",
        "product_indexing": False,
        "engine_activation": False,
        "image": image,
        "source_revision": "b" * 40,
        "finished_at": 1000,
        "cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/adp-dev-eks-cluster",
        "tests": [],
    }
    for language, count, calls in [("python", 17, 4), ("typescript", 28, 6)]:
        receipt["tests"].append(
            {
                "language": language,
                "job_uid": language,
                "deletion_observed": True,
                "records": count,
                "calls": calls,
                "output_sha256": "c" * 64,
                "isolation": {
                    "uid": 1001,
                    "capabilities": 0,
                    "no_new_privileges": True,
                    "root_read_only": True,
                    "credentials_absent": True,
                    "pids_limit": 128,
                    "network": [
                        {"host": host, "port": port, "blocked": True}
                        for host, port in [
                            ("10.0.0.1", 443),
                            ("169.254.169.254", 80),
                            ("1.1.1.1", 443),
                        ]
                    ],
                    "policy_uid": "policy",
                    "policy_spec_sha256": qualification["digest"](
                        live["policy"]["spec"]
                    ),
                    "nodepool_name": "adp-dev-agent-context-parser",
                    "nodepool_uid": "nodepool",
                    "nodepool_spec_sha256": qualification["digest"](
                        live["nodepool"]["spec"]
                    ),
                    "nodeclass_uid": "nodeclass",
                    "nodeclass_spec_sha256": qualification["digest"](
                        live["nodeclass"]["spec"]
                    ),
                },
            }
        )
    receipt["tests"].append(
        {
            "language": "timeout",
            "job_uid": "timeout",
            "deadline_enforced": True,
            "deletion_observed": True,
        }
    )

    def read(command):
        if command[1] == "config":
            return "arn:aws:eks:us-east-1:123456789012:cluster/adp-dev-eks-cluster"
        if command[2] == "networkpolicies":
            return json.dumps(
                {"items": [live["policy"], *live.get("extra_policies", [])]}
            )
        if command[2] == "service":
            return json.dumps({"spec": {"clusterIP": "10.0.0.1"}})
        return json.dumps(live[command[2]])

    return release, receipt, live, read


def test_qualified_image_requires_current_isolation_and_matching_source():
    release, receipt, _, read = fixture()
    assert qualification["verify"](release, receipt, read, now=1001) == receipt["image"]


@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "failed",
        "old",
        "future",
        "source",
        "registry",
        "cluster",
        "missing-test",
        "duplicate-test",
        "cleanup",
        "deadline",
        "calls",
        "network",
        "credentials",
        "policy",
        "extra-policy",
        "nodeclass",
        "nodepool",
    ],
)
def test_unqualified_or_changed_runtime_is_refused(fault):
    release, receipt, live, read = fixture()
    if fault == "absent":
        receipt = None
    elif fault == "failed":
        receipt["status"] = "failed"
    elif fault == "old":
        receipt["finished_at"] = -100000
    elif fault == "future":
        receipt["finished_at"] = 2000
    elif fault == "source":
        receipt["source_revision"] = "d" * 40
    elif fault == "registry":
        receipt["image"] = receipt["image"].replace("123456789012", "999999999999")
    elif fault == "cluster":
        receipt["cluster_arn"] += "-other"
    elif fault == "missing-test":
        receipt["tests"].pop()
    elif fault == "duplicate-test":
        receipt["tests"][1] = deepcopy(receipt["tests"][0])
    elif fault == "cleanup":
        receipt["tests"][0]["deletion_observed"] = False
    elif fault == "deadline":
        receipt["tests"][2]["deadline_enforced"] = False
    elif fault == "calls":
        receipt["tests"][0]["calls"] = 0
    elif fault == "network":
        receipt["tests"][0]["isolation"]["network"][0]["blocked"] = False
    elif fault == "credentials":
        receipt["tests"][0]["isolation"]["credentials_absent"] = False
    elif fault == "policy":
        live["policy"]["spec"]["egress"] = [{}]
    elif fault == "extra-policy":
        live["extra_policies"] = [
            {"metadata": {"name": "allow"}, "spec": {"egress": [{}]}}
        ]
    elif fault == "nodeclass":
        live["nodeclass"]["spec"]["networkPolicy"] = "DefaultAllow"
    elif fault == "nodepool":
        live["nodepool"]["metadata"]["uid"] = "replacement"
    with pytest.raises(ValueError, match="Parser qualification:"):
        qualification["verify"](release, receipt, read, now=1001)


def test_flag_only_declaration_cannot_read_or_write_cluster():
    release, _, _, _ = fixture()

    def forbidden(*args, **kwargs):
        pytest.fail("unqualified engine declaration reached Kubernetes")

    with pytest.raises(ValueError, match="real runtime receipt"):
        gateway["declare"](release, "scip-v1", read=forbidden, run=forbidden)


@pytest.mark.parametrize("fault", [None, "ingestion-drift", "parser-readback"])
def test_structural_declaration_checks_release_and_every_parser_replica(fault):
    import time

    release, receipt, _, runtime_read = fixture()
    receipt["finished_at"] = time.time()
    release["components"]["gateway"] = {"image": "registry/gateway@sha256:" + "d" * 64}
    release["components"]["door"] = {"image": "registry/door@sha256:" + "e" * 64}
    release_tests = runpy.run_path(
        str(ROOT / "modules/agent-context/tests/test_product_context_release.py")
    )
    resources, calls, writes, release_read, run = release_tests[
        "installed_gateway_fixture"
    ](release)
    if fault == "ingestion-drift":
        resources["ingestion-worker"]["spec"]["jobTargetRef"]["template"]["spec"][
            "containers"
        ][0]["image"] = "drift"
    parser_reads = []

    def read(command):
        if command[1] == "config" or command[2] in {
            "networkpolicies",
            "service",
            "nodepool",
            "nodeclass",
        }:
            return runtime_read(command)
        if command[-1] == "PRODUCT_STRUCTURE_PARSER_IMAGE":
            parser_reads.append(command)
            return "wrong" if fault == "parser-readback" else receipt["image"]
        return release_read(command)

    if fault:
        with pytest.raises(
            ValueError,
            match="Scaled ingestion worker"
            if fault == "ingestion-drift"
            else "qualified parser image",
        ):
            gateway["declare"](
                release, "search-v1,scip-v1", read, run, qualification=receipt
            )
        if fault == "ingestion-drift":
            assert not writes
        return
    gateway["declare"](release, "search-v1,scip-v1", read, run, qualification=receipt)
    assert len(parser_reads) == 2
    assert resources[gateway["CONFIG_MAP"]]["data"] == {
        "PRODUCT_CONTEXT_AVAILABLE_ENGINES": "search-v1,scip-v1",
        "PRODUCT_STRUCTURE_PARSER_IMAGE": receipt["image"],
    }
