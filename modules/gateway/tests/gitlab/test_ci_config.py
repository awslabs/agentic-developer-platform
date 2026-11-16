from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.gitlab import ci_config
from src.gitlab.ci_schema import CiSettings


@pytest.fixture
def configured(monkeypatch):
    binding = SimpleNamespace(id="binding", generation=1, credential_id="credential", namespace="123456789012", native_id="us-east-1")
    relation = SimpleNamespace(id="relationship", relationship_revision=1, product_id="product")
    credential = SimpleNamespace(id="credential", user_id="owner")
    environment = {"name": "Dev", "resource_id": "resource", "environment_class": "development"}
    monkeypatch.setattr(ci_config, "verified_connection_evidence", lambda credential: ("attempt", "version", "digest", "verified-at"))
    monkeypatch.setattr(ci_config, "require_product_access", AsyncMock(return_value=SimpleNamespace(member_id="owner")))
    monkeypatch.setattr(ci_config, "login_identity", AsyncMock(return_value={"subject": "owner-login"}))
    monkeypatch.setattr(ci_config, "candidates", AsyncMock(return_value={"dev": (environment, [(binding, relation, credential)])}))
    actor = SimpleNamespace(account_type="human", auth_source="jwt")
    db = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id="owner")))
    return SimpleNamespace(binding=binding, relation=relation, credential=credential, environment=environment, actor=actor, db=db)


async def test_owner_consent_binds_environment_and_verified_connection(configured):
    c = configured
    result = await ci_config.configure(c.db, c.actor, SimpleNamespace(id="product"), {"environments": ["dev"]}, [], {})
    grant = result["grants"]["dev"]
    assert grant["authorized_by"] == "owner" and grant["credential_id"] == "credential"
    assert grant["authority"] == ci_config.authority_snapshot(c.binding, c.relation, c.credential, c.environment)
    assert await ci_config.configure(c.db, c.actor, SimpleNamespace(id="product"), {"environments": []}, [], {"gitlab_ci": result}) == {"grants": {}}


@pytest.mark.parametrize("mutation", ["owner", "missing", "service"])
async def test_linkage_or_membership_does_not_grant_someone_elses_connection(configured, mutation):
    c = configured
    if mutation == "owner":
        c.credential.user_id = "someone-else"
    if mutation == "service":
        c.actor.account_type = "service"
    with pytest.raises(HTTPException):
        await ci_config.configure(
            c.db, c.actor, SimpleNamespace(id="product"), {"environments": ["missing" if mutation == "missing" else "dev"]}, [], {}
        )


@pytest.mark.parametrize("mutation", ["binding", "relationship", "environment", "connection"])
def test_moved_or_changed_authority_invalidates_saved_consent(configured, monkeypatch, mutation):
    c = configured
    before = ci_config.authority_snapshot(c.binding, c.relation, c.credential, c.environment)
    if mutation == "binding":
        c.binding.generation += 1
    elif mutation == "relationship":
        c.relation.product_id = "different-product"
    elif mutation == "environment":
        c.environment["name"] = "Production"
    else:
        monkeypatch.setattr(ci_config, "verified_connection_evidence", lambda credential: ("attempt", "new-version", "digest", "verified-at"))
    assert ci_config.authority_snapshot(c.binding, c.relation, c.credential, c.environment) != before


@pytest.mark.parametrize("payload", [{"environments": ["dev", "dev"]}, {"environments": ["dev"], "role_arn": "arbitrary"}, {"grants": {"dev": {}}}])
def test_api_accepts_environment_selection_only(payload):
    with pytest.raises(ValidationError):
        CiSettings.model_validate(payload)


def test_shared_connections_use_current_product_owner_and_cannot_cross_products():
    product = SimpleNamespace(id="product", owner_user_id="owner")
    credential = SimpleNamespace(product_id="product", user_id=None)
    assert ci_config.can_delegate(credential, "owner", product)
    assert not ci_config.can_delegate(credential, "member", product)
    credential.product_id = "other"
    assert not ci_config.can_delegate(credential, "owner", product)
