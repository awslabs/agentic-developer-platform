"""Trusted ingress discloses only exact, currently authorized registrations."""

import asyncio
import copy
import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.internal import domain_registered_target
from src.internal import domain_workspace_context as lookup
from tests.internal.test_domain_registered_target import domain_row


@pytest.fixture
def state(monkeypatch):
    user = SimpleNamespace(id="owner", org_id="tenant-a", user_kind="human", is_shadow=False)
    db = SimpleNamespace(get=AsyncMock(return_value=user), scalar=AsyncMock(return_value="membership"))
    binding = SimpleNamespace(domain="superplane", org_id="domain-a", adp_org_id="tenant-a")
    target = domain_row()
    row = dict(
        workspace_id="workspace-a", operation_request_json=target["operation_request_json"], permissions="workspace:administer", revoked_at=None
    )
    state = SimpleNamespace(
        db=db,
        user=user,
        binding=binding,
        rows=[row],
        targets={"workspace-a": target},
        calls=[],
        product_context={
            "schema_version": 1,
            "status": "resolved",
            "product": {"id": "product-a", "name": "Product"},
            "project": {"id": "project-a", "name": "Project"},
        },
        tenant_id="tenant-a",
        human_id="owner",
    )

    class Connection:
        async def fetch(self, sql, org, principal, limit):
            assert "w.org_id::text=$1" in sql
            assert "g.workspace_id=w.id AND g.org_id=w.org_id" in sql
            assert "g.principal=$2 AND g.principal_type='human'" in sql
            assert "w.status='registered'" in sql
            assert "LIMIT $3" in sql
            assert (org, principal, limit) == ("domain-a", "subject-a", lookup.MAX_ROWS + 1)
            state.calls.append("fetch")
            return copy.deepcopy(state.rows)

        async def fetchrow(self, sql, workspace_id, org):
            assert org == "domain-a"
            state.calls.append(workspace_id)
            return copy.deepcopy(state.targets.get(workspace_id))

    @asynccontextmanager
    async def connect(selected):
        assert selected is binding
        yield Connection()

    monkeypatch.setattr(lookup, "bindings", lambda: (binding,))
    monkeypatch.setattr(lookup, "login_subject_for_user", AsyncMock(return_value="subject-a"))
    monkeypatch.setattr(lookup, "domain_connect", connect)
    monkeypatch.setattr(domain_registered_target, "domain_connect", connect)
    return state


async def run(state):
    return await lookup.resolve_authorized_workspace_context(
        state.db, work_context=state.product_context, tenant_id=state.tenant_id, human_id=state.human_id
    )


async def test_single_exact_registration_is_selected_without_secrets_or_writes(state):
    assert await run(state) == {
        "status": "resolved",
        "workspaces": [{"id": "workspace-a", "name": "fixture"}],
        "selected_workspace_id": "workspace-a",
    }
    state.db.get.assert_awaited_once_with(lookup.User, "owner", populate_existing=True)
    membership_query = state.db.scalar.await_args.args[0].compile(compile_kwargs={"literal_binds": True})
    assert "tenant_memberships.user_id = 'owner'" in str(membership_query)
    assert "tenant_memberships.tenant_id = 'tenant-a'" in str(membership_query)
    assert "tenant_memberships.revoked_at IS NULL" in str(membership_query)
    assert "is_active" not in str(membership_query)
    assert state.calls == ["fetch", "workspace-a"]
    assert not hasattr(state.db, "commit")


async def test_trusted_ingress_uses_explicit_identity_without_record_or_grant(state):
    result = await lookup.resolve_authorized_workspace_context(state.db, tenant_id="tenant-a", human_id="owner", work_context=state.product_context)
    assert result == {"status": "resolved", "workspaces": [{"id": "workspace-a", "name": "fixture"}], "selected_workspace_id": "workspace-a"}
    state.db.get.assert_awaited_once_with(lookup.User, "owner", populate_existing=True)


@pytest.mark.parametrize("scope", [None, [], {}, {"schema_version": 1, "status": "resolved", "product": [], "project": "project-a"}])
async def test_invalid_ingress_context_is_unbound_without_read(state, scope):
    assert await lookup.resolve_authorized_workspace_context(state.db, tenant_id="tenant-a", human_id="owner", work_context=scope) == {
        "status": "unbound",
        "workspaces": [],
    }
    state.db.get.assert_not_awaited()


@pytest.mark.parametrize("tenant_id,human_id", [("", "owner"), ("tenant-a", ""), (None, "owner"), ("tenant-a", None)])
async def test_missing_ingress_identity_discloses_no_choices(state, tenant_id, human_id):
    assert await lookup.resolve_authorized_workspace_context(
        state.db, tenant_id=tenant_id, human_id=human_id, work_context=state.product_context
    ) == {"status": "unavailable", "workspaces": [], "code": "workspace_authority_unavailable"}
    state.db.get.assert_not_awaited()


async def test_output_bytes_are_bounded_without_partial_selection(state, monkeypatch):
    monkeypatch.setattr(lookup, "MAX_CONTEXT_BYTES", 1)
    assert await lookup.resolve_authorized_workspace_context(
        state.db, tenant_id="tenant-a", human_id="owner", work_context=state.product_context
    ) == {"status": "unavailable", "workspaces": [], "code": "workspace_lookup_limit"}


async def test_multiple_registrations_require_selection(state):
    state.rows.append({**state.rows[0], "workspace_id": "workspace-b"})
    state.targets["workspace-b"] = copy.deepcopy(state.targets["workspace-a"])
    result = await run(state)
    assert result == {
        "status": "selection_required",
        "workspaces": [{"id": "workspace-a", "name": "fixture"}, {"id": "workspace-b", "name": "fixture"}],
    }


@pytest.mark.parametrize("change", ["tenant", "missing_user", "user_tenant", "bot", "shadow", "membership", "subject"])
async def test_no_current_owner_authority_discloses_no_choices(state, monkeypatch, change):
    if change == "tenant":
        state.tenant_id = "tenant-b"
    elif change == "missing_user":
        state.db.get.return_value = None
    elif change == "user_tenant":
        state.user.org_id = "tenant-b"
    elif change == "bot":
        state.user.user_kind = "bot"
    elif change == "shadow":
        state.user.is_shadow = True
    elif change == "membership":
        state.db.scalar.return_value = None
    else:
        monkeypatch.setattr(lookup, "login_subject_for_user", AsyncMock(return_value=None))
    assert await run(state) == {"status": "unavailable", "workspaces": [], "code": "workspace_authority_unavailable"}
    assert not state.calls


@pytest.mark.parametrize("status", ["unbound", "selection_required", "unavailable"])
async def test_unresolved_product_never_reads_domain(state, status):
    state.product_context["status"] = status
    assert await run(state) == {"status": "unbound", "workspaces": []}
    assert not state.calls
    state.db.get.assert_not_awaited()


@pytest.mark.parametrize("change", ["none", "different_tenant", "different_domain", "ambiguous"])
async def test_only_unique_current_superplane_binding_is_used(state, monkeypatch, change):
    candidate = copy.copy(state.binding)
    if change == "different_tenant":
        candidate.adp_org_id = "tenant-b"
    elif change == "different_domain":
        candidate.domain = "other"
    monkeypatch.setattr(lookup, "bindings", lambda: () if change == "none" else (candidate, state.binding) if change == "ambiguous" else (candidate,))
    result = await run(state)
    assert result["status"] == ("unavailable" if change == "ambiguous" else "unbound")
    assert result["workspaces"] == []
    assert not state.calls


@pytest.mark.parametrize("change", ["product", "project", "revoked", "permission", "duplicate", "missing", "unregistered", "digest", "credential"])
async def test_ineligible_workspace_never_selected(state, change):
    row = state.rows[0]
    target = state.targets["workspace-a"]
    if change in {"product", "project"}:
        receipt = json.loads(row["operation_request_json"])
        receipt[change + "_id"] = "other"
        row["operation_request_json"] = json.dumps(receipt)
    elif change == "revoked":
        row["revoked_at"] = "yesterday"
    elif change == "permission":
        row["permissions"] = "organization:administer workspace:unknown"
    elif change == "duplicate":
        state.rows.append(dict(row))
    elif change == "missing":
        state.rows.clear()
    elif change == "unregistered":
        target["cluster_status"] = "failed"
    elif change == "digest":
        target["actual_state_json"]["external_registration"]["binding_digest"] = "changed"
    else:
        target["adp_credential_ids_json"] = "[]"
    assert await run(state) == {"status": "unavailable", "workspaces": [], "code": "workspace_not_found"}


@pytest.mark.parametrize(
    "permissions", ["workspace:read", "workspace:provision", "workspace:administer", "workspace:spend", "workspace:renew_credential"]
)
async def test_read_permission_expansion_is_discovery_only(state, permissions):
    state.rows[0]["permissions"] = permissions
    assert (await run(state))["status"] == "resolved"


@pytest.mark.parametrize("raw", ["not-json", "null", "[]", "{}", "x" * 65537, "[" * 2000 + "]" * 2000])
async def test_malformed_row_does_not_hide_valid_candidate(state, raw):
    state.rows.insert(0, {**state.rows[0], "workspace_id": "malformed", "operation_request_json": raw})
    assert (await run(state))["selected_workspace_id"] == "workspace-a"


async def test_receipt_scope_is_rechecked_after_discovery(state):
    target = state.targets["workspace-a"]
    receipt = json.loads(target["operation_request_json"])
    receipt["product_id"] = "different-product"
    target["operation_request_json"] = json.dumps(receipt)
    target["actual_state_json"]["external_registration"]["binding_digest"] = hashlib.sha256(
        json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert (await run(state))["workspaces"] == []


async def test_incomplete_scan_does_not_select_partial_choices(state):
    state.rows *= lookup.MAX_ROWS + 1
    assert await run(state) == {"status": "unavailable", "workspaces": [], "code": "workspace_lookup_limit"}
    assert state.calls == ["fetch"]


async def test_dependency_error_and_timeout_are_sanitized(state, monkeypatch):
    state.db.get.side_effect = RuntimeError("sensitive postgres endpoint and password")
    expected = {"status": "unavailable", "workspaces": [], "code": "workspace_lookup_unavailable"}
    assert await run(state) == expected
    state.db.get.side_effect = lambda *args, **kwargs: state.user
    monkeypatch.setattr(lookup, "LOOKUP_TIMEOUT_SECONDS", 0)

    async def slow(*args, **kwargs):
        await asyncio.sleep(1)

    state.db.get.side_effect = slow
    assert await run(state) == expected


async def test_cancellation_propagates(state):
    state.db.get.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await run(state)


@pytest.mark.parametrize("access", [True, False])
async def test_management_workspaces_inherit_current_product_access_without_grants(state, monkeypatch, access):
    from fastapi import HTTPException

    from src.auth import product_aws_authority
    from tests.internal.test_domain_registered_target import shared_row

    member = AsyncMock(side_effect=None if access else HTTPException(403, "Product membership removed"))
    project = AsyncMock(return_value="project-a")
    monkeypatch.setattr(product_aws_authority, "require_product_member", member)
    monkeypatch.setattr(product_aws_authority, "current_project", project)
    state.rows.clear()
    expected_workspaces = set()
    for name in ("workspace-a", "workspace-b"):
        target = shared_row(name)
        target["platform_eligible"] = True
        target["actual_state_json"]["external_registration"]["management_namespace"] = True
        workspace_id = target["workspace_id"]
        expected_workspaces.add(workspace_id)
        state.targets[workspace_id] = target
        state.rows.append(dict(workspace_id=workspace_id, operation_request_json=target["operation_request_json"], permissions=None, revoked_at=None))
    result = await run(state)
    if access:
        assert result["status"] == "selection_required"
        assert {item["id"] for item in result["workspaces"]} == expected_workspaces
        member.assert_awaited_once_with(state.db, user_id="owner", org_id="tenant-a", product_id="product-a")
        project.assert_awaited_once()
    else:
        assert result["workspaces"] == []
