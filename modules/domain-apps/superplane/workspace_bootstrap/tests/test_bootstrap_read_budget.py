"""Exercise the complete managed orchestration, including teardown, offline."""

from dataclasses import replace

from . import authority_integration_support as composition
from . import test_integration as fixture
from .test_authority_runtime_postgres import Cloud


def test_managed_bootstrap_keeps_policy_reads_bounded_and_records_substages(
    tmp_path, monkeypatch
):
    compose = composition.compose_authority
    reads = []
    original = Cloud.list_associated_access_policies

    def compose_managed(*args):
        factory = compose(*args)
        factory.original_allocation_id = "synthetic-original-allocation"
        factory.release = replace(factory.release, reader_renewal=True)
        return factory

    def policies(self, **kwargs):
        reads.append(kwargs)
        return original(self, **kwargs)

    monkeypatch.setattr(composition, "compose_authority", compose_managed)
    monkeypatch.setattr(Cloud, "list_associated_access_policies", policies)
    cluster = fixture._FakeCluster()
    # Explicit supported core-addons fixture; unknown addon ownership remains a
    # separate refusal test and is never silently accepted by production code.
    cluster.deployments.pop(("kube-system", "ebs-csi-controller"))
    outcome, store = fixture._run(cluster, tmp_path, management=True)
    assert outcome.ready and outcome.registered
    assert len(reads) <= 350, len(reads)
    import json

    records = [
        json.loads(row["progress_json"]) for row in store.authority_rows.values()
    ]
    assert len(records) == 1
    progress = json.loads(next(iter(store.authority_rows.values()))["observation_json"])
    assert "bootstrap_progress" not in records[0]
    assert progress["failed_stage"] is None
    assert (
        progress["steps"]["3.2"]["completed_items"]
        == progress["steps"]["3.2"]["total_items"]
        == 29
    )
    assert all(
        progress["steps"][step]["state"] == "completed"
        for step in ("3.1", "3.2", "3.3", "3.4", "3.5", "3.6", "3.7")
    )
    assert records[0]["phase"] == "revoked" and records[0]["complete"] is True
