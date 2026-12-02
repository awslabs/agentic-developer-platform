"""Owned catalog provisioning survives response loss without changing its intent."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_catalog_provision import prepare_membership
from tests.e2e.product_onboarding.test_product_catalog_fixture import LocalState


@pytest.fixture
def setup(tmp_path):
    binding = {"run_id": "owned-run", "source_revision": "a" * 40,
               "tenant_id": "tenant", "actor_id": "owner"}
    state = LocalState(binding)
    product = {"product_id": "product", "project_id": "project", "product_name": "Owned Product"}
    state.document["cases"] = {"scope": {"manifest": {**binding, **product}}}
    profile = {"product_id": "product", "project_id": "project", "revision": 1,
               "product": {"name": "Owned Product", "purpose": "Original purpose", "intended_users": ["Maintainers"]}}
    receipts, calls = {}, []
    failure = {"lost": False}

    class Response:
        status = 201

        def __init__(self, data, status=201):
            self.data, self.status = data, status

        def json(self):
            return deepcopy(self.data)

    def post(url, *, data, headers, timeout):
        assert timeout == 30_000 and headers["Authorization"] == "Bearer offline-token"
        key = headers["Idempotency-Key"]
        calls.append((url, deepcopy(data), key))
        # Intent must have been durable before either native write.
        assert any(entry.get("provision") for entry in state.document["catalog"]["portfolios"])
        if key in receipts:
            assert receipts[key][0] == (url, data)
        else:
            receipt = {"id": "record-" + str(len(receipts)), "revision": "1", "change_id": "change-" + key}
            receipts[key] = ((url, deepcopy(data)), receipt)
        if failure["lost"] and url.endswith("/memberships"):
            failure["lost"] = False
            raise TimeoutError("write response lost after remote commit")
        return Response(receipts[key][1])

    provider = SimpleNamespace(
        state=state, binding=binding, run_id=binding["run_id"], base_url="https://catalog.invalid",
        owner={"access_token": "offline-token"}, headers=lambda _: {"Authorization": "Bearer offline-token"},
        request=SimpleNamespace(get=lambda *args, **kwargs: Response(profile, status=200), post=post),
    )
    tmp_path.chmod(0o700)
    options = {"clock": "2026-11-14T00:00:00Z", "requirements_revision": "b" * 40,
               "fixture_path": tmp_path / "membership.json"}
    return provider, product, options, receipts, calls, failure, profile


def test_two_native_portfolios_and_memberships_are_published_only_after_receipts(setup):
    provider, product, options, receipts, calls, _, _ = setup
    prepare_membership(provider, product, **options)
    assert options["fixture_path"].is_file() and len(receipts) == 4
    assert len(calls) == 4
    assert provider.state.document["catalog"]["cleanup_pending"] is True
    with pytest.raises(FileExistsError):
        prepare_membership(provider, product, **options)
    assert len(calls) == 4


def test_lost_response_replays_original_payload_and_key_even_if_profile_revision_advances(setup):
    provider, product, options, receipts, calls, failure, profile = setup
    failure["lost"] = True
    with pytest.raises(TimeoutError):
        prepare_membership(provider, product, **options)
    assert not options["fixture_path"].exists()
    assert len(receipts) == 2
    profile["revision"] = 2
    prepare_membership(provider, product, **options)
    assert len(receipts) == 4 and len(calls) == 6
    assert calls[0] == calls[2] and calls[1] == calls[3]
    assert calls[1][1]["product_ref"]["record_revision"] == "1"


def test_foreign_product_cannot_be_used_as_owned_fixture(setup):
    provider, product, options, _, calls, _, _ = setup
    with pytest.raises(ValueError, match="durably owned"):
        prepare_membership(provider, {**product, "product_id": "foreign"}, **options)
    assert calls == [] and "catalog" not in provider.state.document


def test_changed_product_baseline_is_not_adopted_during_retry(setup):
    provider, product, options, _, calls, failure, profile = setup
    failure["lost"] = True
    with pytest.raises(TimeoutError):
        prepare_membership(provider, product, **options)
    profile["product"]["purpose"] = "Changed while retrying"
    with pytest.raises(ValueError, match="baseline differs"):
        prepare_membership(provider, product, **options)
    assert len(calls) == 2
