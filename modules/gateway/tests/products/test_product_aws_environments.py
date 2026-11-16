"""The Product's AWS environments are listed with a reason, never silently omitted (#10058).

Phase 0 of docs/design/product-aws-credentials-for-desktop-agents.md. The behaviour that
matters is the inverse of the old one: a member who is not the connection owner must SEE
the Product's AWS account together with the reason they cannot use it, instead of receiving
an empty array that cannot be told apart from "this Product has no AWS account".
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from src.products.aws_environments import connection_reason, product_aws_environments
from src.products.models import ProductSourceBinding
from tests.products.membership import add_team_member
from tests.products.test_i08_api import mutation
from tests.products.test_i10 import setup_aws


async def environment(test_client, db_session, app, source_member, monkeypatch, *, key, consent=True):
    """A verified AWS environment bound to the member's Product; returns (product_id, credential)."""
    path, selection, credential, secret = await setup_aws(test_client, db_session, app, source_member, monkeypatch)
    monkeypatch.setattr("src.auth.vault_routes.get_secrets_manager", lambda: secret)
    created = await test_client.post(path, json=selection, headers=mutation(1, key))
    assert created.status_code == 201, created.text
    binding = await db_session.get(ProductSourceBinding, (source_member.org_id, created.json()["id"]))
    credential.agent_consent = consent
    await db_session.commit()
    product_id = path.split("/v1/products/")[1].split("/")[0]
    return product_id, credential, binding, secret


@pytest.mark.asyncio
async def test_the_connection_owner_sees_the_environment_as_available(test_client, db_session, app, source_member, monkeypatch):
    product_id, _, binding, secret = await environment(test_client, db_session, app, source_member, monkeypatch, key="aws_env_owner_1234567")
    response = await test_client.get(f"/v1/products/{product_id}/aws-environments")
    assert response.status_code == 200, response.text
    view = response.json()
    assert view["unavailable_reason"] is None
    assert len(view["environments"]) == 1
    entry = view["environments"][0]
    assert entry["account_id"] == secret.account
    assert entry["available"] is True
    assert entry["reason"] is None and entry["next_action"] is None
    assert entry["binding_id"] == binding.id
    # A read must never hand back the connection's own secrets or external id.
    assert "external_id" not in response.text and "secret_arn" not in response.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_without_agent_consent_the_reason_is_named_rather_than_the_account_hidden(test_client, db_session, app, source_member, monkeypatch):
    product_id, _, _, secret = await environment(
        test_client, db_session, app, source_member, monkeypatch, key="aws_env_consent_123456", consent=False
    )
    view = (await test_client.get(f"/v1/products/{product_id}/aws-environments")).json()
    entry = view["environments"][0]
    # The account is still named. The old Dev Box list dropped it entirely, which is what
    # made the refusal indistinguishable from an absent account.
    assert entry["account_id"] == secret.account
    assert entry["available"] is False
    assert entry["reason"] == "product_aws_consent_required"
    assert entry["next_action"]


@pytest.mark.asyncio
async def test_another_team_member_sees_the_account_and_why_they_cannot_use_it_yet(test_client, db_session, app, source_member, monkeypatch):
    """Personal trust stays private until explicitly shared and verified for the Product."""
    from src.auth.aws_connection_authority import connection_binding
    from src.products.models import Product
    from src.shared.models.organization import User

    product_id, credential, _, secret = await environment(test_client, db_session, app, source_member, monkeypatch, key="aws_env_member_123456")
    product = await db_session.get(Product, (source_member.org_id, product_id))
    colleague = User(
        id="colleague-aws-env",
        org_id=source_member.org_id,
        email="colleague@example.test",
        name="Colleague",
        user_kind="human",
        is_shadow=False,
        team_id=product.team_id,
    )
    db_session.add(colleague)
    await db_session.flush()
    await add_team_member(db_session, SimpleNamespace(user_id=colleague.id, org_id=colleague.org_id, team_id=product.team_id))
    await db_session.commit()

    view = await product_aws_environments(db_session, product, user_id=colleague.id)

    assert len(view["environments"]) == 1
    entry = view["environments"][0]
    assert entry["account_id"] == secret.account  # named, not hidden
    assert entry["available"] is False
    assert entry["reason"] == "product_aws_grant_absent"  # and not "not a member"
    assert entry["next_action"]
    # The owner is unaffected by the colleague's answer.
    owner_view = await product_aws_environments(db_session, product, user_id=credential.user_id)
    assert owner_view["environments"][0]["available"] is True

    # Model explicit conversion followed by successful verification of product trust.
    credential.user_id = None
    credential.product_id = product.id
    credential.aws_verified_binding = connection_binding(credential)
    await db_session.commit()
    shared_view = await product_aws_environments(db_session, product, user_id=colleague.id)
    assert shared_view["environments"][0]["available"] is True
    assert shared_view["environments"][0]["reason"] is None


@pytest.mark.asyncio
async def test_someone_outside_the_product_team_is_told_that_and_not_the_grant_reason(test_client, db_session, app, source_member, monkeypatch):
    from src.products.models import Product

    product_id, _, _, _ = await environment(test_client, db_session, app, source_member, monkeypatch, key="aws_env_outsider_1234")
    product = await db_session.get(Product, (source_member.org_id, product_id))
    view = await product_aws_environments(db_session, product, user_id="not-on-this-team")
    assert view["unavailable_reason"] == "product_aws_not_a_member"
    assert [e["reason"] for e in view["environments"]] == ["product_aws_not_a_member"]


@pytest.mark.asyncio
async def test_a_product_with_no_aws_account_says_so_instead_of_returning_an_empty_list(test_client, db_session, source_member):
    from tests.products.test_i10 import setup_source

    path, _ = await setup_source(test_client, db_session, source_member)
    product_id = path.split("/v1/products/")[1].split("/")[0]
    view = (await test_client.get(f"/v1/products/{product_id}/aws-environments")).json()
    assert view["environments"] == []
    assert view["unavailable_reason"] == "product_aws_no_environment"
    assert view["next_action"]


@pytest.mark.asyncio
async def test_an_archived_product_reports_one_blocker_for_every_environment(test_client, db_session, app, source_member, monkeypatch):
    from src.products.models import Product

    product_id, _, _, _ = await environment(test_client, db_session, app, source_member, monkeypatch, key="aws_env_archive_12345")
    product = await db_session.get(Product, (source_member.org_id, product_id))
    product.lifecycle_status = "retired"
    await db_session.commit()
    view = (await test_client.get(f"/v1/products/{product_id}/aws-environments")).json()
    assert view["unavailable_reason"] == "product_aws_product_archived"
    assert [e["reason"] for e in view["environments"]] == ["product_aws_product_archived"]


@pytest.mark.asyncio
async def test_a_product_the_caller_cannot_see_is_not_found_rather_than_unavailable(test_client, source_member):
    # Visibility is decided before any AWS reasoning, so a caller learns nothing about a
    # Product they cannot see -- not even that it has no AWS account. An authenticated
    # member asking about an unknown Product gets the same answer as for a foreign one.
    assert (await test_client.get("/v1/products/does-not-exist/aws-environments")).status_code == 404


def credential(**overrides):
    base = dict(
        id="cred-1",
        expires_at=None,
        scopes={"status": "verified", "account_id": "123456789012"},
        agent_consent=True,
        aws_external_id="ext",
        aws_verified_at=datetime.now(UTC),
        aws_verification_attempt="attempt",
        aws_verified_version_id="v1",
        aws_verified_binding="matching",
    )
    return SimpleNamespace(**{**base, **overrides})


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"agent_consent": False}, ("product_aws_consent_required", None)),
        ({"scopes": {"permission_tier": "deploy-bootstrap"}}, ("product_aws_bootstrap_connection", None)),
        ({"expires_at": datetime.now(UTC) - timedelta(minutes=1)}, ("product_aws_connection_unverified", "connection_expired")),
        ({"scopes": {"status": "pending"}}, ("product_aws_connection_unverified", "never_verified")),
        ({"aws_verified_at": None}, ("product_aws_connection_unverified", "never_verified")),
        ({"aws_external_id": None}, ("product_aws_connection_unverified", "never_verified")),
        ({"aws_verified_version_id": None}, ("product_aws_connection_unverified", "secret_rotated")),
        ({"aws_verified_binding": "moved"}, ("product_aws_connection_unverified", "metadata_changed")),
    ],
)
def test_each_cause_keeps_its_own_name_instead_of_one_collapsed_conflict(overrides, expected, monkeypatch):
    """Decision 7: the six causes `verified_connection_evidence` merges are split here.

    Without this, a caller is told only "connection not verified" and cannot tell a
    connection that was never verified from one whose secret rotated under it.
    """
    monkeypatch.setattr("src.shared.domain_provider_contract.reserved", lambda _: False)
    monkeypatch.setattr("src.products.aws_environments.connection_binding", lambda _: "matching")
    assert connection_reason(credential(**overrides)) == expected


def test_a_fully_verified_consented_connection_has_no_reason(monkeypatch):
    monkeypatch.setattr("src.shared.domain_provider_contract.reserved", lambda _: False)
    monkeypatch.setattr("src.products.aws_environments.connection_binding", lambda _: "matching")
    assert connection_reason(credential()) is None
