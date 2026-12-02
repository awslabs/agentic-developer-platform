"""Run renewal through the installed synchronous Bridge and native SQL journal."""

from datetime import datetime, timedelta

import pytest
from superplane_bootstrap.errors import BootstrapRefused
from superplane_bootstrap.kube_grants import KubeGrants
from workspace_provisioning.credential_controller import registry, renewal
from workspace_provisioning.credential_controller.__main__ import Bridge

from .credential_renewal_harness import RenewalHarness


@pytest.fixture
def controller(bootstrap_harness, tmp_path, monkeypatch):
    return RenewalHarness(bootstrap_harness, tmp_path, monkeypatch)


def process_cycle(controller, member, *, retiring=False):
    async def acquire():
        async with controller.postgres.connect() as connection:
            return await registry.acquire(
                connection, controller.authority, controller.holder
            )

    controller.fence = controller.postgres.run(acquire())
    bridge = Bridge(
        controller.postgres._pool,
        controller.postgres._loop._loop,
        controller.authority,
        controller.holder,
        controller.fence,
    )
    bridge.member = member
    bridge.namespace_uid = controller.namespace_uids[member.workspace_id]
    bridge.retiring = retiring
    bridge.check()

    class Transport:
        def __init__(self, api):
            self.client = api

        @property
        def resources(self):
            # Production Deferred.resources and token refresh re-enter this exact
            # Bridge check rather than the harness's stateless authorize method.
            bridge.check()
            return self.client

    engine = renewal.Renewal(
        authority=controller.authority,
        store=bridge.store,
        authorize=bridge.authorize,
        issuer_grants=KubeGrants(
            Transport(controller.issuer_api),
            controller.authority.target(member.workspace_id),
        ),
        projector_grants=KubeGrants(
            Transport(controller.projector_api),
            controller.authority.target(member.workspace_id, management=True),
        ),
        directory=controller.directory,
    )
    engine.reconcile(member, bridge.namespace_uid, retiring=retiring)


def test_bridge_rotation_and_revocation_preserve_native_binding_state(
    controller, monkeypatch
):
    member, peer = controller.members
    process_cycle(controller, member)
    process_cycle(controller, peer)
    assert {row["state"] for row in controller.rows(member)} == {"active"}

    class RotationClock:
        @staticmethod
        def now(tz):
            return datetime.now(tz) + timedelta(minutes=6)

    with monkeypatch.context() as future:
        future.setattr(renewal, "datetime", RotationClock)
        process_cycle(controller, member)
    assert {(r["revision"], r["state"]) for r in controller.rows(member)} == {
        (1, "revoking"),
        (2, "active"),
    }
    process_cycle(controller, member)
    assert {(r["revision"], r["state"]) for r in controller.rows(member)} == {
        (1, "revoked"),
        (2, "active"),
    }
    assert {row["revision"] for row in controller.rows(peer)} == {1}


def test_bridge_resumes_lost_projection_without_issuing_same_token_twice(controller):
    member = controller.members[0]
    controller.projector_api.lose_publish = True
    with pytest.raises(BootstrapRefused, match="CAS failed"):
        process_cycle(controller, member)
    assert {r["state"] for r in controller.rows(member)} == {"issued"}
    issued = len(controller.issuer_api.tokens)
    process_cycle(controller, member)
    assert {r["state"] for r in controller.rows(member)} == {"active"}
    assert len(controller.issuer_api.tokens) == issued + 1
