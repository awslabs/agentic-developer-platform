"""CI reads bind native Task proof and current Product source ownership."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src import l5_security_remediation as flow


@pytest.mark.parametrize("change", [None, "publication", "source", "owner"])
async def test_ci_requires_same_native_publication_and_current_product_owner(monkeypatch, change):
    publication = {"provider": "gitlab", "number": 1, "head_revision": "a" * 40}
    receipt = {"task_id": "original", "task_request": {"frozen": "request"}, "publication": publication}
    frozen = {"alias": "app", "binding": {"provider": "gitlab", "repository_id": "27"}}
    observed = {"validated_commit": "a" * 40, "publication": publication}
    proof = AsyncMock(return_value=(observed if change != "publication" else {"publication": {}}, frozen))
    monkeypatch.setattr("src.l5_security_publication.observation", proof)
    source = AsyncMock(side_effect=[{"repository_id": "27"}, {"repository_id": "other" if change == "source" else "27"}])
    if change == "owner":
        source.side_effect = HTTPException(404)
    monkeypatch.setattr(flow, "source_repository", source)

    async def provider(**kwargs):
        assert kwargs["frozen"] == frozen and kwargs["publication"] == publication and kwargs["task_id"] == "original"
        await kwargs["authorize"]()
        return {"state": "blocked", "head_revision": "a" * 40, "reason_codes": ["failing_checks"]}

    reader = AsyncMock(side_effect=provider)
    monkeypatch.setattr("src.agentauth.task_repository_ci.observe", reader)
    actor = SimpleNamespace(org_id="tenant")
    if change:
        with pytest.raises(HTTPException) as error:
            await flow.publication_ci(actor, "run", receipt, db="db", lock_sources=False)
        assert error.value.status_code == {"publication": 409, "source": 403, "owner": 404}[change]
        if change != "source":
            reader.assert_not_awaited()
    else:
        assert (await flow.publication_ci(actor, "run", receipt, db="db", lock_sources=False))["state"] == "blocked"
        assert proof.call_args.kwargs["with_repository"] is True
        assert proof.call_args.kwargs["lock_sources"] is False
