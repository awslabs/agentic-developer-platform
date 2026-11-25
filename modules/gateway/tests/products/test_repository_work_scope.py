"""Authenticated forge context uses exact source bindings and current access."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, func, select

from src.products.models import Product, ProductProjectBinding, ProductSourceBinding, Project, ProjectRun
from src.products.repository_work_scope import MAX_CHOICES, MAX_CONTEXT_BYTES, resolve_source_work_context
from src.products.work_scope import ProjectScopeError
from src.shared.models.organization import Organization, TeamMembership, User
from src.shared.models.vault import ChannelTenantMap, InstallationRevocation
from tests.products.membership import add_team_member


@pytest.fixture
async def context(db_session, valid_token_context):
    actor = valid_token_context
    db_session.add(Organization(id=actor.org_id, name="Fixture tenant"))
    db_session.add(User(id=actor.user_id, org_id=actor.org_id, team_id=actor.team_id, email="member@example.test", user_kind="human"))
    await add_team_member(db_session, actor)
    await db_session.commit()
    db_session.add(ChannelTenantMap(id="context-connection", provider="github", provider_scope_id="7", org_id=actor.org_id, installation_id="17"))
    await db_session.commit()
    return SimpleNamespace(
        actor=actor,
        tenant_id=actor.org_id,
        human_id=actor.user_id,
        installation_id=17,
        admitted_project=None,
        source={"provider": "github", "instance": "https://github.com", "repository_id": 34, "repository": "example/research", "issue": 10},
    )


async def add_pair(db, context, product="product-a", project="project-a", *, visible=True, native="34", installation="context-connection"):
    actor = context.actor
    if await db.get(Product, (actor.org_id, product)) is None:
        db.add(
            Product(
                tenant_id=actor.org_id,
                id=product,
                name=f"Name {product}",
                purpose="Fixture",
                intended_users=[],
                owner_user_id=actor.user_id,
                team_id=actor.team_id if visible else None,
                starting_point="idea",
                created_by=actor.user_id,
            )
        )
    db.add(Project(tenant_id=actor.org_id, id=project, name=f"Name {project}", owner_user_id=actor.user_id))
    await db.flush()
    relation = ProductProjectBinding(tenant_id=actor.org_id, product_id=product, project_id=project, is_base=False, provenance={})
    source = ProductSourceBinding(
        tenant_id=actor.org_id,
        project_id=project,
        kind="repository",
        provider="github",
        installation_id=installation,
        namespace="7",
        native_id=native,
        desired={},
        status="healthy",
    )
    db.add_all([relation, source])
    await db.commit()
    return relation, source


async def resolve(db, context):
    return await resolve_source_work_context(
        db,
        tenant_id=context.tenant_id,
        human_id=context.human_id,
        source=context.source,
        installation_id=context.installation_id,
        admitted_project=context.admitted_project,
    )


async def test_github_exact_context_does_not_create_attribution_or_base_project(db_session, context):
    relation, _ = await add_pair(db_session, context)
    result = await resolve(db_session, context)
    assert result == {
        "schema_version": 1,
        "status": "resolved",
        "choices": [],
        "source": {"provider": "github", "instance": "https://github.com", "repository_id": 34, "repository": "example/research", "issue": 10},
        "product": {"id": "product-a", "name": "Name product-a"},
        "project": {"id": "project-a", "name": "Name project-a"},
    }
    assert await db_session.scalar(select(func.count()).select_from(ProjectRun)) == 0
    assert not relation.is_base and not db_session.new and not db_session.dirty


@pytest.mark.parametrize("same_product", [False, True])
async def test_ambiguity_is_exact_project_pair_without_arbitrary_selection(db_session, context, same_product):
    await add_pair(db_session, context)
    await add_pair(db_session, context, "product-a" if same_product else "product-b", "project-b")
    result = await resolve(db_session, context)
    assert result["status"] == "selection_required"
    assert {row["project"]["id"] for row in result["choices"]} == {"project-a", "project-b"}


async def test_inaccessible_candidate_names_and_ids_are_not_exposed(db_session, context):
    await add_pair(db_session, context, "private-product", "private-project", visible=False)
    await add_pair(db_session, context)
    result = await resolve(db_session, context)
    assert result["status"] == "resolved" and "private" not in str(result)


@pytest.mark.parametrize(
    "change", ["native_id", "revoked", "unlinked", "unverified", "archived_project", "archived_product", "ended_relation", "membership"]
)
async def test_absent_current_mapping_never_guesses_from_names(db_session, context, change):
    relation, source = await add_pair(db_session, context)
    if change == "native_id":
        source.native_id = "35"
    elif change in {"revoked", "unverified"}:
        source.status = change
    elif change == "unlinked":
        source.status, source.unlinked_at = "unlinked", datetime.now(UTC)
    elif change == "ended_relation":
        relation.valid_to = datetime.now(UTC) + timedelta(seconds=1)
    elif change == "membership":
        await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == context.actor.user_id))
    else:
        model, identity = (Project, "project-a") if change == "archived_project" else (Product, "product-a")
        row = await db_session.get(model, (context.actor.org_id, identity))
        row.archived_at = datetime.now(UTC)
    await db_session.commit()
    result = await resolve(db_session, context)
    assert result["status"] == "unbound" and result["choices"] == [] and "product" not in result


@pytest.mark.parametrize("change", ["tenant", "installation", "disputed", "revoked_installation", "wrong_connection"])
async def test_current_source_and_installation_boundaries(db_session, context, change):
    _, source = await add_pair(db_session, context)
    if change == "tenant":
        context.tenant_id = "another-tenant"
    elif change == "installation":
        context.installation_id = 99
    elif change == "disputed":
        connection = await db_session.get(ChannelTenantMap, "context-connection")
        connection.ownership_disputed = True
    elif change == "wrong_connection":
        db_session.add(
            ChannelTenantMap(id="other-connection", provider="github", provider_scope_id="8", org_id=context.actor.org_id, installation_id="99")
        )
        await db_session.flush()
        source.installation_id = "other-connection"
    else:
        db_session.add(InstallationRevocation(installation_id="17", org_id=context.actor.org_id))
    await db_session.commit()
    if change in {"disputed", "wrong_connection"}:
        assert (await resolve(db_session, context))["status"] == "unbound"
    else:
        with pytest.raises(ProjectScopeError):
            await resolve(db_session, context)


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository_id", None),
        ("repository_id", "34"),
        ("repository_id", True),
        ("repository_id", 0),
        ("issue", False),
        ("issue", 0),
        ("repository", "$(secret)"),
        ("repository", "x" * 513),
        ("instance", "https://other.example.test"),
        ("provider", "unknown"),
        ("extra", "untrusted"),
    ],
)
async def test_invalid_source_is_refused_without_guessing(db_session, context, field, value):
    await add_pair(db_session, context)
    context.source[field] = value
    with pytest.raises(ProjectScopeError):
        await resolve(db_session, context)


async def test_display_name_does_not_override_native_repository_identity(db_session, context):
    await add_pair(db_session, context)
    context.source["repository"] = "renamed/research"
    assert (await resolve(db_session, context))["product"]["id"] == "product-a"
    context.source["repository_id"] = 35
    assert (await resolve(db_session, context))["status"] == "unbound"


@pytest.mark.parametrize("unicode_names", [False, True])
async def test_candidate_and_response_bounds_preserve_ambiguity(db_session, context, unicode_names):
    for index in range(MAX_CHOICES + 2):
        await add_pair(db_session, context, f"product-{index:02}", f"project-{index:02}")
    if unicode_names:
        for model in (Product, Project):
            for row in (await db_session.scalars(select(model))).all():
                row.name = "界" * 200
        await db_session.commit()
    result = await resolve(db_session, context)
    assert result["status"] == "selection_required" and result["choices_truncated"] is True
    assert 1 <= len(result["choices"]) <= MAX_CHOICES
    assert len(json.dumps(result).encode()) <= MAX_CONTEXT_BYTES


@pytest.mark.parametrize("identity,value", [("tenant_id", ""), ("human_id", ""), ("tenant_id", None), ("human_id", None)])
async def test_missing_trusted_identity_is_refused(db_session, context, identity, value):
    setattr(context, identity, value)
    with pytest.raises(ProjectScopeError):
        await resolve(db_session, context)


@pytest.mark.parametrize("installation", [None, True, 0, "17"])
async def test_github_requires_verified_installation(db_session, context, installation):
    context.installation_id = installation
    with pytest.raises(ProjectScopeError):
        await resolve(db_session, context)


async def test_github_cannot_supply_an_admitted_project_override(db_session, context):
    context.admitted_project = {"product_id": "product-a", "project_id": "project-a", "relationship_revision": 1}
    with pytest.raises(ProjectScopeError):
        await resolve(db_session, context)


@pytest.mark.parametrize(
    "change", [None, "missing", "empty_project", "null_revision", "bool_revision", "revision", "membership", "archived", "ended"]
)
async def test_gitlab_uses_current_admitted_project_without_run_or_default(db_session, context, change):
    relation, _ = await add_pair(db_session, context)
    await add_pair(db_session, context, "product-b", "project-b")
    context.source.update(provider="gitlab", instance="https://gitlab.example.test")
    context.installation_id = None
    context.admitted_project = {"product_id": "product-a", "project_id": "project-a", "relationship_revision": 1}
    if change == "missing":
        context.admitted_project = None
    elif change == "empty_project":
        context.admitted_project["project_id"] = ""
    elif change == "null_revision":
        context.admitted_project["relationship_revision"] = None
    elif change == "bool_revision":
        context.admitted_project["relationship_revision"] = True
    elif change == "revision":
        context.admitted_project["relationship_revision"] = 2
    elif change == "membership":
        await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == context.actor.user_id))
    elif change == "archived":
        project = await db_session.get(Project, (context.actor.org_id, "project-a"))
        project.archived_at = datetime.now(UTC)
    elif change == "ended":
        relation.valid_to = datetime.now(UTC)
    await db_session.commit()
    if change is None:
        result = await resolve(db_session, context)
        assert result["status"] == "resolved" and result["project"]["id"] == "project-a"
        assert result["source"] == context.source
        assert await db_session.scalar(select(func.count()).select_from(ProjectRun)) == 0
        assert not relation.is_base and not db_session.new and not db_session.dirty
    else:
        with pytest.raises(ProjectScopeError):
            await resolve(db_session, context)


async def test_lookup_does_not_autoflush_unrelated_pending_changes(db_session, context):
    await add_pair(db_session, context)
    pending = Project(tenant_id=context.actor.org_id, id="pending", name="Pending", owner_user_id=context.actor.user_id)
    db_session.add(pending)
    assert (await resolve(db_session, context))["status"] == "resolved"
    assert pending in db_session.new
