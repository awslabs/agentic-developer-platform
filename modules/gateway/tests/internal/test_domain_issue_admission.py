"""First-use issue admission binds the real invocation without a seeded ProductRun."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import delete

from src.agentauth.bootstrap import BootstrapRefusedError
from src.budget.run_binding import RunBindingResolver
from src.internal import domain_issue_admission, domain_registered_target
from src.products.models import ProjectRun
from src.shared.database import get_db
from tests.internal import test_domain_serving_results as source_fixtures
from tests.internal import test_paid_domain_operation_postgres as paid_fixtures

source_context = source_fixtures.source_context
paid = paid_fixtures.paid
pg_server = paid_fixtures.pg_server
pg_url = paid_fixtures.pg_url
store = paid_fixtures.store
kubernetes = paid_fixtures.kubernetes


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "credential",
        "pod",
        "source",
        "workspace",
        "consent",
        "conflict",
        "installation",
        "owner",
        "placed_owner",
        "unverified_owner",
        "ambiguous_owner",
    ],
)
@pytest.mark.parametrize("workspace_mode", ["dedicated", "management"])
@pytest.mark.parametrize("with_compute", [False, True])
async def test_first_registered_issue_uses_protected_invocation_and_current_authority(
    paid, source_context, monkeypatch, fault, with_compute, workspace_mode
):
    context = source_context
    if fault in {"placed_owner", "unverified_owner", "ambiguous_owner"}:
        from src.shared.identity.workspaces import PLACEMENT_VERIFICATION
        from src.shared.models.organization import Department, Team, User
        from src.shared.models.vault import UserIdentity

        owner = await context.db.get(User, "owner")
        owner.cognito_sub = None
        await context.db.flush()
        context.db.add(Department(id="home-department", org_id="other-tenant", name="Home"))
        context.db.add(Team(id="home-team", org_id="other-tenant", department_id="home-department", name="Home"))
        await context.db.flush()
        context.db.add(User(id="home-login", org_id="other-tenant", team_id="home-team", email="home@example.invalid", cognito_sub="human"))
        context.db.add(
            UserIdentity(
                user_id="owner",
                org_id="tenant",
                team_id="team",
                provider="cognito",
                provider_user_id="human",
                verification_method="self_attested" if fault == "unverified_owner" else PLACEMENT_VERIFICATION,
            )
        )
        if fault == "ambiguous_owner":
            context.db.add(
                UserIdentity(
                    user_id="owner",
                    org_id="tenant",
                    team_id="team",
                    provider="cognito",
                    provider_user_id="another-login",
                    verification_method=PLACEMENT_VERIFICATION,
                )
            )
        await context.db.commit()
    await context.db.execute(delete(ProjectRun))
    await context.db.commit()
    assert await context.db.get(ProjectRun, ("tenant", "original-run")) is None
    if fault == "owner":
        context.db.add(
            ProjectRun(
                tenant_id="tenant",
                run_id="original-run",
                product_id="product-a",
                project_id="project-a",
                relationship_revision=1,
                owner_user_id="another-owner",
            )
        )
        await context.db.commit()
    execution = context.store._read("TENANT#tenant", "EXEC#original-run")
    execution.update(status={"S": "active"}, arrived_at={"S": "exact-origin"})
    grant_record = context.store._read("TENANT#tenant", "GRANT#original-run#1")
    if fault == "source":
        grant_record["repo_scope"] = {"SS": ["example/elsewhere"]}
    records = {"EXEC#original-run": execution, "GRANT#original-run#1": grant_record}
    caller = SimpleNamespace(invocation_id="original-run", tenant_id="tenant")
    grant = SimpleNamespace(tenant_id="tenant", authority=SimpleNamespace(human_id="owner", org_id="tenant"))

    def authenticate(credential, pod):
        if credential != "verified-run-token" or pod != "verified-pod-token":
            raise BootstrapRefusedError("credential or Pod refused")
        return None, caller, execution, grant

    origin = {
        "tenant_id": {"S": "tenant"},
        "actor_user_id": {"S": "owner"},
        "root_human_id": {"S": "owner"},
        "is_human_rooted": {"BOOL": True},
        "correlation_id": {"S": "original-run"},
    }
    runtime = SimpleNamespace(
        authenticate=Mock(side_effect=authenticate),
        validate_flow=AsyncMock(),
        store=SimpleNamespace(
            _read=lambda partition, key: deepcopy(records[key]), client=SimpleNamespace(get_item=Mock(return_value={"Item": origin}))
        ),
    )
    monkeypatch.setattr("src.agentauth.routes.get_agent_runtime", lambda: runtime)
    table = SimpleNamespace(
        query=Mock(
            return_value={
                "Items": [
                    {
                        "event_id": "original-run",
                        "tenant_id": "tenant",
                        "user_id": "owner",
                        "root_human_id": "owner",
                        "is_human_rooted": True,
                        "correlation_id": "original-run",
                        "status": "in_progress",
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(domain_issue_admission, "RunBindingResolver", lambda **kwargs: RunBindingResolver("events", "us-east-1", table=table))
    import json

    from tests.internal.test_domain_registered_target import domain_row

    row = domain_row()
    if workspace_mode == "management":
        import hashlib

        from tests.internal.test_domain_registered_target import shared_row

        row = shared_row(context.operation["workspace_id"])
        row["org_id"] = context.binding.org_id
        row["membership"]["org_id"] = context.binding.org_id
        row["registration"]["org_id"] = context.binding.org_id
        generation = hashlib.sha256(
            (
                "superplane-membership:v1:"
                + json.dumps([row["org_id"], row["workspace_id"], row["cluster_id"], row["operation_id"]], separators=(",", ":"))
            ).encode()
        ).hexdigest()
        row["membership"].update(generation=generation, credential_reference_id="membership:" + generation)
        row["platform_eligible"] = True
        row["actual_state_json"]["external_registration"]["management_namespace"] = True
        if fault == "workspace":
            row["membership"]["state"] = "removed"
    row["adp_org_id"] = "tenant"

    class Domain:
        async def fetchval(self, query, *args):
            return row["operation_request_json"]

        async def fetchrow(self, query, *args):
            return deepcopy(row)

        async def fetch(self, query, *args):
            assert args[-1] == "human"
            if workspace_mode == "management":
                return []
            return [{"permissions": "workspace:provision", "revoked_at": "revoked" if fault == "workspace" else None}]

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def connect(binding):
        yield Domain()

    monkeypatch.setattr(domain_issue_admission, "domain_connect", connect)
    monkeypatch.setattr(domain_registered_target, "domain_connect", connect)
    if fault == "consent":
        context.credential.agent_consent = False
        await context.db.commit()
    if fault == "installation":
        from src.shared.models.vault import InstallationRevocation

        context.db.add(InstallationRevocation(installation_id="5", org_id="tenant"))
        await context.db.commit()

    async def database():
        yield context.db

    paid.client._transport.app.dependency_overrides[get_db] = database
    payload = {
        "domain": "superplane",
        "org_id": context.binding.org_id,
        "workspace_id": context.operation["workspace_id"],
        "request_sha256": "a" * 64,
        "run_credential": "wrong" if fault == "credential" else "verified-run-token",
        "workload_token": "wrong" if fault == "pod" else "verified-pod-token",
    }
    if with_compute:
        from src.shared.models.vault import UserCredential

        payload["compute_connection"] = {
            "provider": "nebius",
            "credential_id": "90000000-0000-0000-0000-000000000001",
            "tenant_id": "tenant-fixture0001",
            "project_id": "project-fixture0001",
        }
        context.db.add(
            UserCredential(
                id=payload["compute_connection"]["credential_id"],
                org_id="tenant",
                user_id="owner",
                service="nebius",
                credential_type="config_file",
                label="compute",
                secret_arn="never-read-compute-secret",
                agent_consent=True,
                scopes={"nebius_tenant_id": "tenant-fixture0001"},
            )
        )
        await context.db.commit()
    assert (await paid.post("/issue-admission", payload, role="worker")).status_code == 403
    response = await paid.post("/issue-admission", payload, role="producer")
    if fault not in {None, "conflict", "placed_owner"}:
        assert response.status_code == 403, response.text
        await context.db.rollback()
        retained = await context.db.get(ProjectRun, ("tenant", "original-run"))
        if fault == "owner":
            assert retained.owner_user_id == "another-owner"
        else:
            assert retained is None
        return
    assert response.status_code == 200, response.text
    assert response.json()["subject"] == "human"
    assert response.json()["user_id"] == "owner"
    assert response.json()["product_run_id"] == "original-run"
    assert response.json()["source"]["issue"] == 27
    if with_compute:
        assert response.json()["compute_connection"] == {
            **payload["compute_connection"],
            "owner_user_id": "owner",
            "org_id": "tenant",
        }
        assert "never-read-compute-secret" not in response.text
    else:
        assert "compute_connection" not in response.json()
    attributed = await context.db.get(ProjectRun, ("tenant", "original-run"))
    assert (attributed.owner_user_id, attributed.product_id, attributed.project_id, attributed.flow_id) == ("owner", "product-a", "project-a", None)
    assert attributed.parent_run_id is None
    assert runtime.store.client.get_item.call_args.kwargs["Key"]["arrived_at"] == {"S": "exact-origin"}
    if fault == "conflict":
        selected = json.loads(row["operation_request_json"])
        selected["product_id"] = "other-product"
        row["operation_request_json"] = json.dumps(selected, sort_keys=True, separators=(",", ":"))
        import hashlib

        row["actual_state_json"]["external_registration"]["binding_digest"] = hashlib.sha256(row["operation_request_json"].encode()).hexdigest()
        response = await paid.post("/issue-admission", {**payload, "workspace_id": "20000000-0000-0000-0000-000000000099"}, role="producer")
        assert response.status_code == 403
        await context.db.rollback()
        retained = await context.db.get(ProjectRun, ("tenant", "original-run"))
        assert retained.product_id == "product-a"
