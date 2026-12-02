"""The real installation entrypoint prepares inventory once, never adopts a tenant cluster."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4
import json

import pytest
from superplane_bootstrap.errors import BootstrapRefused
from workspace_bootstrap.tests.conftest import ORG_ID
from workspace_provisioning.credential_controller import __main__ as controller
from workspace_provisioning.credential_controller.registry import Authority

from .test_credential_authority import authority_document


def setup(monkeypatch, database, *, management=True):
    doc = authority_document(
        org_id=ORG_ID, management_cluster="shared" if management else "other"
    )
    authority = Authority.read(str(uuid4()), json.dumps(doc))
    store = database()
    issuer = SimpleNamespace(
        target=authority.target(str(uuid4())),
        observed_cluster_created_at=datetime(2026, 1, 1, tzinfo=UTC),
        client=SimpleNamespace(client=SimpleNamespace(close=lambda: None)),
    )

    class Resources:
        def get(self, *, api_version, kind):
            def read(**kwargs):
                value = (
                    doc["projection"]["namespace_uid"]
                    if kind == "Namespace"
                    else (
                        doc["projection"]["reader_secret_uid"]
                        if kwargs["name"] == doc["projection"]["reader_secret"]
                        else doc["projection"]["mutator_secret_uid"]
                    )
                )
                return SimpleNamespace(metadata=SimpleNamespace(uid=value))

            return SimpleNamespace(get=read)

    projector = SimpleNamespace(
        client=SimpleNamespace(
            resources=Resources(), client=SimpleNamespace(close=lambda: None)
        )
    )

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield store._connection

    monkeypatch.setattr(controller, "source_identity", lambda _authority: object())
    monkeypatch.setattr(
        controller, "compose_transports", lambda *_args: (issuer, projector)
    )
    return authority, store, issuer, Pool()


def test_explicit_management_install_registers_once_without_workspace_or_resource_ownership(
    monkeypatch, database, loop
):
    authority, store, _issuer, pool = setup(monkeypatch, database)
    loop.run(controller.register(pool, authority, prepare_management=True))
    loop.run(controller.register(pool, authority, prepare_management=True))
    clusters = store.fetch(
        "SELECT id::text,workspace_id,status,sharing_enabled,platform_eligible FROM clusters"
    )
    assert clusters == [
        {
            "id": authority.document["cluster_id"],
            "workspace_id": None,
            "status": "registered",
            "sharing_enabled": True,
            "platform_eligible": True,
        }
    ]
    assert store.fetch("SELECT count(*) AS n FROM cloud_accounts") == [{"n": 1}]
    assert store.fetch("SELECT count(*) AS n FROM cluster_credential_authorities") == [
        {"n": 1}
    ]
    assert store.fetch("SELECT count(*) AS n FROM workspaces") == [{"n": 0}]
    assert store.fetch(
        "SELECT adp_credential_ids_json,cross_account_role_arn FROM cloud_accounts"
    ) == [{"adp_credential_ids_json": "[]", "cross_account_role_arn": None}]


@pytest.mark.parametrize(
    "change", ["ordinary-registration", "other-cluster", "missing-incarnation"]
)
def test_prepare_is_explicit_and_requires_same_verified_management_target(
    monkeypatch, database, loop, change
):
    authority, store, issuer, pool = setup(
        monkeypatch, database, management=change != "other-cluster"
    )
    if change == "missing-incarnation":
        issuer.observed_cluster_created_at = None
    with pytest.raises(BootstrapRefused):
        loop.run(
            controller.register(
                pool, authority, prepare_management=change != "ordinary-registration"
            )
        )
    assert store.fetch("SELECT count(*) AS n FROM clusters") == [{"n": 0}]
    assert store.fetch("SELECT count(*) AS n FROM cloud_accounts") == [{"n": 0}]
    assert store.fetch("SELECT count(*) AS n FROM cluster_credential_authorities") == [
        {"n": 0}
    ]


@pytest.mark.parametrize("change", ["owner", "incarnation", "endpoint", "sharing"])
def test_preparation_cannot_reassign_existing_cluster_or_mutate_on_conflict(
    monkeypatch, database, loop, change
):
    authority, store, issuer, pool = setup(monkeypatch, database)
    loop.run(controller.register(pool, authority, prepare_management=True))
    if change == "owner":
        loop.run(
            store._connection.execute("UPDATE clusters SET workspace_id=$1", uuid4())
        )
    elif change == "incarnation":
        issuer.observed_cluster_created_at += timedelta(days=1)
    elif change == "endpoint":
        loop.run(
            store._connection.execute(
                "UPDATE clusters SET endpoint='https://replacement.example.test'"
            )
        )
    else:
        loop.run(store._connection.execute("UPDATE clusters SET sharing_enabled=false"))
    before = store.fetch(
        "SELECT * FROM clusters WHERE id=$1", UUID(authority.document["cluster_id"])
    )
    with pytest.raises(BootstrapRefused):
        loop.run(controller.register(pool, authority, prepare_management=True))
    assert (
        store.fetch(
            "SELECT * FROM clusters WHERE id=$1", UUID(authority.document["cluster_id"])
        )
        == before
    )
    assert store.fetch("SELECT count(*) AS n FROM cloud_accounts") == [{"n": 1}]
