"""A receipt selects fresh scratch without touching the stopped attempt's files."""

from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from workspace_provisioning.bootstrap_retry import retry_directory
from workspace_provisioning.runtime_config import LifecycleRefused
from workspace_provisioning.terraform import operation_directory


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", [None, "scope", "key", "fence", "workspace", "artifact", "mutation"]
)
async def test_retry_directory_preserves_original_and_refuses_substitution(
    tmp_path, monkeypatch, fault
):
    original = operation_directory(
        tmp_path, "org", "workspace", "operation", create=True
    )
    original.joinpath("retained-original").write_text("never overwrite")
    lease = SimpleNamespace(
        org_id="org", workspace_id="workspace", operation_id="operation", fence_token=3
    )
    operation = SimpleNamespace(
        grant=SimpleNamespace(lease=lease),
        plan_digest="plan",
        request=SimpleNamespace(parameters={"lifecycle_artifact_id": "artifact"}),
    )
    proof = {
        "evidence_kind": "bootstrap-journal-barrier-v1",
        "bootstrap_mutations_started": False,
        "source_artifact_id": "artifact",
    }
    receipt = dict(
        org_id="org",
        workspace_id="workspace",
        operation_id="operation",
        plan_digest="plan",
        source_fence=1,
        replacement_key="retry-key",
        recovery_scope="unstarted-bootstrap",
        reauthorization_id="fresh-decision",
    )
    if fault in {"scope", "key", "workspace"}:
        receipt[
            {
                "scope": "recovery_scope",
                "key": "replacement_key",
                "workspace": "workspace_id",
            }[fault]
        ] = "foreign"
    elif fault == "fence":
        receipt["source_fence"] = 3
    elif fault == "artifact":
        proof["source_artifact_id"] = "foreign"
    elif fault == "mutation":
        proof["bootstrap_mutations_started"] = True
    receipt["proof"] = json.dumps(proof)

    @asynccontextmanager
    async def connect():
        yield object()

    async def read(connection, operation_id):
        assert operation_id == "operation"
        return receipt

    monkeypatch.setattr("workspace_provisioning.bootstrap_retry.receipt_for", read)
    context = SimpleNamespace(connect=connect, state_root=tmp_path)
    call = SimpleNamespace(idempotency_key="retry-key")
    if fault:
        with pytest.raises(LifecycleRefused):
            await retry_directory(operation, context, call)
        assert list(original.parent.iterdir()) == [original]
    else:
        retry = await retry_directory(operation, context, call)
        assert retry != original and list(retry.iterdir()) == []
        assert set(original.parent.iterdir()) == {original, retry}
        with pytest.raises(FileExistsError):
            await retry_directory(operation, context, call)
    assert original.joinpath("retained-original").read_text() == "never overwrite"
