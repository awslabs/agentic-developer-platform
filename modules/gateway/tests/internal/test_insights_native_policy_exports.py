"""Native exports reject mixed authority and policy changes during export."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.internal import insights_usage_export as usage
from src.orchestration import insights_export as delivery
from src.products import insights_native_policy


@pytest.mark.asyncio
@pytest.mark.parametrize("module,endpoint,source", [(usage, usage.usage_export, "adp.usage"), (delivery, delivery.lineage_export, "adp.delivery")])
async def test_policy_export_fences_both_headers_and_rechecks_page(monkeypatch, module, endpoint, source):
    actor = object()
    monkeypatch.setattr(module, "service_actor", lambda request: actor)
    monkeypatch.setattr(module, "require_service_operation", lambda *args: None)
    monkeypatch.setattr(module, "get_settings", lambda: SimpleNamespace(token_secret_key="secret"))
    scope = ("insights-policy:cell:1", "tenant", 1, 1, ("worker", "owner"), (source,), "binding", 1)
    authorize = AsyncMock(return_value=scope)
    monkeypatch.setattr(insights_native_policy, "native_policy_scope", authorize)
    export = AsyncMock(return_value={"items": [], "complete": True})
    monkeypatch.setattr(module, "export_page", export)
    arguments = dict(
        request=object(),
        source_stream="project",
        product_id="product",
        project_id="project",
        limit=50,
        cursor=None,
        delegation_id=None,
        insights_policy=scope[0],
        db=SimpleNamespace(rollback=AsyncMock()),
    )
    assert (await endpoint(**arguments))["complete"] is True
    assert authorize.await_count == 2
    assert export.await_args.kwargs["tenant_id"] == "tenant"
    assert export.await_args.kwargs["policy_revision"].startswith("insights-policy:")
    for changes in ({"delegation_id": "legacy"}, {"source_stream": "tenant-reconciliation"}):
        with pytest.raises(HTTPException) as denied:
            await endpoint(**{**arguments, **changes})
        assert denied.value.status_code == 403
    authorize.side_effect = [scope, (*scope[:-1], 2)]
    with pytest.raises(HTTPException) as denied:
        await endpoint(**arguments)
    assert denied.value.status_code == 403
