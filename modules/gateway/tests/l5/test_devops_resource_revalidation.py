import json
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.adapters.devops.aws_access import AccessDenied
from l5_services.devops.resource_scope import ResourceSelection

from src import l5_devops_resource_revalidation as resources


@pytest.mark.parametrize("failure", [None, "drift", "denied", "owner"])
async def test_expired_proof_is_only_usable_after_unchanged_real_readback(monkeypatch, failure):
    selection = ResourceSelection(
        account_id="123456789012",
        region="us-east-1",
        role_arn="arn:aws:iam::123456789012:role/reader",
        setup_role_arn="arn:aws:iam::123456789012:role/setup",
        connection_ref={},
        workload_kind="lambda",
        resource_arn="arn:aws:lambda:us-east-1:123456789012:function:app",
        telemetry_arn="arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/app:*",
    )
    observed = {
        "resource_selection": asdict(selection),
        "effective_scope": {"policy": "original"},
        "checked_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "association_id": "association",
        "expires_at": (datetime.now(UTC) - timedelta(minutes=45)).isoformat(),
    }
    original = deepcopy(observed)
    config = SimpleNamespace(
        current_revision=1,
        configuration_id="config",
        product_id="p",
        project_id="j",
        owner_id="other" if failure == "owner" else "owner",
        handoff_state="linked",
    )
    version = SimpleNamespace(hash="hash")

    async def get(model, key, **kwargs):
        return config if model is resources.Configuration else version

    db = SimpleNamespace(info={}, get=get)
    binding = SimpleNamespace(
        tenant_id="tenant",
        binding_id="binding",
        configuration_id="config",
        generation=1,
        native_resource_ref={"record_id": "space"},
        provider_identity={"account_id": "123456789012"},
        product_id="p",
        project_id="j",
    )
    provider = SimpleNamespace(client=lambda name: name)
    selected = AsyncMock(return_value=provider)
    monkeypatch.setattr(resources.DevopsService, "selected_provider", selected)
    fresh = {**observed, "checked_at": datetime.now(UTC).isoformat()}
    if failure == "drift":
        fresh["effective_scope"] = {"policy": "broader"}
    verify = AsyncMock(return_value=fresh, side_effect=AccessDenied("provider_read_denied") if failure == "denied" else None)
    monkeypatch.setattr(resources.AWSAccessAdapter, "verify_session", verify)
    receipt = SimpleNamespace(resource_observation=observed)
    if failure:
        with pytest.raises(HTTPException):
            await resources.revalidate(db, binding, receipt, "owner")
        assert not db.info["devops_resource_revalidation"]
    else:
        await resources.revalidate(db, binding, receipt, "owner")
        await resources.revalidate(db, binding, receipt, "owner")
        assert verify.await_count == 1 and verify.call_args.kwargs["reconcile_only"] is True
        policy = selected.call_args.kwargs["session_policy"]
        assert "CreateAssociation" not in policy and "PutRolePolicy" not in policy
        association_reads = [s for s in json.loads(policy)["Statement"] if "aidevops:GetAssociation" in s["Action"]]
        assert len(association_reads) == 1
        assert association_reads[0]["Resource"] == [
            "arn:aws:aidevops:us-east-1:123456789012:agentspace/space",
            "arn:aws:aidevops:us-east-1:123456789012:agentspace/space/association/association",
        ]
    assert observed == original
