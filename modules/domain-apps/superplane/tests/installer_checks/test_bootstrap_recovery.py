# ruff: noqa: F811 -- shared fixture injection.
"""Source qualification is read-only and refuses changed owner, image or policy."""

import copy
from datetime import datetime, timedelta, timezone
import json

import pytest

from installation import bootstrap_recovery as owner
from workspace_provisioning.tests.test_lifecycle_policy import policy
from .test_provider_authority import setup as setup


@pytest.mark.parametrize("source_number", [0, 1])
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "worker-active",
        "dispatch-active",
        "source-image",
        "source-hash",
        "source-uid",
        "policy-mutable",
        "owner",
    ],
)
def test_bootstrap_source_collector_requires_exact_provenance_without_writes(
    setup, monkeypatch, fault, source_number
):
    setup.run(check_only=False)
    before = setup.state.writes
    boundary = owner.source_contract()
    image, qualified = list(boundary.QUALIFIED_SOURCES.items())[source_number]
    doc = setup.doc
    authority = doc["authority"]
    original = {
        "status": "installed-and-verified",
        "installation_id": authority["installation_id"],
        "environment": {
            "namespace": "superplane-demo",
            "cluster": doc["management_cluster"],
            "account_id": authority["account_id"],
        },
    }
    descriptor = {k: authority[k] for k in ("org_id", "workspace_id")}
    descriptor.update(
        operation_id="original",
        plan_digest="a" * 64,
        source_key="original-key",
        source_fence=1,
        source_principal="invocation#1",
        source_pod_name="worker",
        source_pod_uid="uid",
        workload_binding="uid",
        source_acquired_at=(
            datetime.now(timezone.utc) - timedelta(hours=2)
        ).isoformat(),
    )
    selected = policy()
    selected["runtime"]["management_public_access"] = {
        "vpc_id": "vpc-0123456789abcdef0",
        "nat_gateway_ids": ["nat-0123456789abcdef0"],
    }
    selected["runtime"]["workspace_variables"].update(
        cluster_endpoint_public_access=True,
        cluster_endpoint_public_access_cidrs=["52.22.137.37/32"],
    )
    worker = {
        "image": "registry/worker@" + image,
        "env": [
            {
                "name": "SUPERPLANE_LIFECYCLE_POLICY_FILE",
                "value": "/run/policy/lifecycle.json",
            }
        ],
        "volumeMounts": [
            {"name": "policy", "mountPath": "/run/policy", "readOnly": True}
        ],
    }
    pod = {
        "metadata": {"creationTimestamp": "2026-01-02T00:00:00Z"},
        "spec": {
            "containers": [worker],
            "volumes": [{"name": "policy", "configMap": {"name": "policy"}}],
        },
    }
    objects = {
        "scaledjob": {
            "metadata": {"annotations": {"autoscaling.keda.sh/paused": "true"}}
        },
        "deployment": {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "superplane-api",
                                "env": [
                                    {
                                        "name": "SUPERPLANE_OPERATION_DISPATCH_ENABLED",
                                        "value": "false",
                                    }
                                ],
                            }
                        ]
                    }
                }
            }
        },
        "pods": {"items": []},
        "configmap": {
            "immutable": True,
            "metadata": {"creationTimestamp": "2026-01-01T00:00:00Z"},
            "data": {
                "lifecycle.json": json.dumps(
                    {"version": 1, "tenants": {authority["org_id"]: selected}}
                )
            },
        },
    }
    hashes = copy.deepcopy(qualified["hashes"])
    if fault == "worker-active":
        objects["pods"]["items"] = [{"status": {"phase": "Running"}}]
    elif fault == "dispatch-active":
        objects["deployment"]["spec"]["template"]["spec"]["containers"][0]["env"][0][
            "value"
        ] = "true"
    elif fault == "source-image":
        worker["image"] = "other@sha256:" + "0" * 64
    elif fault == "source-hash":
        hashes["workspace_provisioning/runtime.py"] = "0" * 64
    elif fault == "source-uid":
        descriptor["source_pod_uid"] = "replaced"
    elif fault == "policy-mutable":
        objects["configmap"]["immutable"] = False
    elif fault == "owner":
        setup.state.selected_role_id = "another-role"
    monkeypatch.setattr(owner, "installed_config", lambda *args: setup.config)
    monkeypatch.setattr(
        owner,
        "source_pod",
        lambda *args, **kwargs: (
            pod,
            {"creation_event_id": "create", "terminal_event_ids": ["done"]},
        ),
    )

    def run():
        return owner.collect(
            doc,
            original,
            descriptor,
            setup.session,
            read_kube=lambda *args: json.dumps(objects[args[3]]),
            read_sources=lambda *args: hashes,
        )

    if fault:
        with pytest.raises(ValueError):
            run()
    else:
        evidence = run()
        assert evidence["source_image"] == worker["image"]
        assert evidence["evidence_kind"] == "bootstrap-journal-barrier-v1"
        assert "bootstrap_mutations_started" not in evidence
    assert setup.state.writes == before
