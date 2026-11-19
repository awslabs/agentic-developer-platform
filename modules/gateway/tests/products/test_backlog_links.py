"""Named backlog and plan links are shared Product metadata, readable without a connector."""

import asyncio

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select

from src.auth.dependencies import get_current_user
from src.products.models import ProductSourceBinding
from src.products.shared_profile import ProfileLink, SharedProfilePatch
from src.shared.models.organization import TeamMembership
from src.shared.models.vault import ChannelTenantMap, UserCredential
from tests.products.test_i01 import HEADERS, REQUEST
from tests.products.test_i04 import GatewayClient, cli
from tests.products.test_i08_api import mutation
from tests.products.test_shared_profile import knowledge_store as knowledge_store

LINKS = {
    "engineering": {"label": "Engineering", "provider": "github", "url": "https://github.example.test/orgs/example/projects/1"},
    "support": {"label": "Support", "provider": "jira", "url": "https://jira.example.test/jira/software/projects/SUP/boards/2?quickFilter=3"},
    "platform": {"label": "Platform", "provider": "gitlab", "url": "https://gitlab.example.test/example/platform/-/boards/4"},
}


@pytest.fixture(params=["backlog_links", "plan_links"])
def link_field(request):
    return request.param


def link_list(links):
    return [{"id": key, **value} for key, value in links.items()]


@pytest.mark.asyncio
@pytest.mark.usefixtures("knowledge_store")
async def test_multiple_links_roundtrip_through_product_project_cli_history_and_completion(
    test_client, db_session, source_member, monkeypatch, link_field
):
    monkeypatch.setattr("boto3.client", lambda *args, **kwargs: pytest.fail("Profile links must not contact a provider"))
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    shared = f"/v1/products/{product_id}/profile"
    scope = f"/v1/products/{product_id}/projects/{project_id}"
    patch = {"profile_configuration": {link_field: LINKS}}
    headers = mutation(1, "backlog_links_initial_1234")
    saved = await test_client.patch(shared, json=patch, headers=headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()["shared_profile"][link_field] == link_list(LINKS)
    read = (await test_client.get(shared)).json()
    assert read["resources"] == []
    assert next(s for s in read["completion"]["sections"] if s["id"] == "backlog")["status"] == (
        "complete" if link_field == "backlog_links" else "missing"
    )

    client = GatewayClient(test_client, asyncio.get_running_loop())

    async def show(pid=project_id, *extra):
        args = cli.parser().parse_args(["show", "--product", product_id, "--project", pid, "--json", *extra])
        return (await asyncio.to_thread(cli.execute, args, client))["detail"]

    assert (await show())["shared_profile"][link_field] == link_list(LINKS)
    other = await test_client.post(
        f"/v1/products/{product_id}/projects", json={"mode": "create", "name": "Launch"}, headers=mutation(2, "backlog_links_project_1234")
    )
    assert other.status_code == 201, other.text
    assert (await show(other.json()["project_id"]))["shared_profile"][link_field] == link_list(LINKS)

    renamed = {**LINKS["support"], "label": "Customer support"}
    updated = await test_client.patch(
        shared,
        json={"profile_configuration": {link_field: {"support": renamed, "engineering": None}}},
        headers=mutation(3, "backlog_links_update_1234"),
    )
    assert updated.status_code == 200, updated.text
    assert (await show())["shared_profile"][link_field] == link_list({"support": renamed, "platform": LINKS["platform"]})
    assert (await show(project_id, "--revision", "2"))["shared_profile"][link_field] == link_list(LINKS)
    replay = await test_client.patch(shared, json=patch, headers=headers)
    assert replay.status_code == 200 and replay.json()["revision"] == 2
    assert replay.json()["shared_profile"][link_field] == link_list(LINKS)
    stale = await test_client.patch(shared, json=patch, headers=mutation(3, "backlog_links_stale_1234"))
    assert stale.status_code == 412
    assert (await test_client.get(scope)).json()["revision"] == 4

    removed = await test_client.patch(
        shared,
        json={"profile_configuration": {link_field: {"support": None, "platform": None}}},
        headers=mutation(4, "backlog_links_remove_1234"),
    )
    assert removed.status_code == 200, removed.text
    read = (await test_client.get(shared)).json()
    assert read[link_field] == []
    assert next(s for s in read["completion"]["sections"] if s["id"] == "backlog")["status"] == "missing"
    for model in (ProductSourceBinding, ChannelTenantMap, UserCredential):
        assert await db_session.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("knowledge_store")
async def test_links_keep_product_authority_and_reject_duplicate_names(test_client, db_session, app, source_member, link_field):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    shared = f"/v1/products/{product_id}/profile"
    scope = f"/v1/products/{product_id}/projects/{project_id}"
    patch = {"profile_configuration": {link_field: LINKS}}
    saved = await test_client.patch(shared, json=patch, headers=mutation(1, "backlog_links_auth_1234"))
    assert saved.status_code == 200, saved.text
    duplicate = await test_client.patch(
        shared,
        json={"profile_configuration": {link_field: {"new": {**LINKS["platform"], "label": "engineering"}}}},
        headers=mutation(2, "backlog_links_duplicate_1234"),
    )
    assert duplicate.status_code == 422
    assert duplicate.json()["detail"]["code"] == (
        "profile_backlog_labels_must_be_unique" if link_field == "backlog_links" else "profile_plan_labels_must_be_unique"
    )
    assert (await test_client.get(shared)).json()[link_field] == link_list(LINKS)
    foreign = source_member.model_copy(update={"org_id": "other-tenant"})
    app.dependency_overrides[get_current_user] = lambda: foreign
    assert (await test_client.get(scope)).status_code == 404
    assert (await test_client.get(shared)).status_code == 404
    app.dependency_overrides[get_current_user] = lambda: source_member
    await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == source_member.user_id))
    await db_session.commit()
    assert (await test_client.get(shared)).status_code == 404
    assert (await test_client.get(scope)).status_code == 404
    assert (await test_client.get(scope + "/revisions/2")).status_code == 404
    assert (await test_client.patch(shared, json=patch, headers=mutation(2, "backlog_links_denied_1234"))).status_code == 404


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "http://jira.example.test/board",
        "https://user:password@jira.example.test/board",
        "https://jira.example.test\\@evil.test",
        "https://jira.example.test/board\npath",
    ],
)
def test_backlog_links_reject_unsafe_urls(url):
    with pytest.raises(ValidationError):
        ProfileLink(label="Backlog", provider="jira", url=url)


@pytest.mark.parametrize("provider", ["jira", "github", "gitlab"])
def test_links_accept_self_hosted_provider_urls_with_filters(provider):
    link = ProfileLink(label="  Product backlog  ", provider=provider, url="https://backlog.example.test/work?filter=team%20one#board")
    assert link.label == "Product backlog"
    assert link.url == "https://backlog.example.test/work?filter=team%20one#board"


@pytest.mark.parametrize("value", [{"label": " "}, {"provider": "unknown"}, {"token": "not-a-profile-field"}])
def test_link_schema_rejects_invalid_labels_providers_and_credentials(value, link_field):
    with pytest.raises(ValidationError):
        SharedProfilePatch(**{link_field: {"entry": {**LINKS["support"], **value}}})


@pytest.mark.asyncio
@pytest.mark.usefixtures("knowledge_store")
async def test_plan_edits_keep_backlogs_and_completion_intact(test_client, source_member):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201
    shared = f"/v1/products/{created.json()['product_id']}/profile"
    backlog = {"release": {"label": "Release", "provider": "jira", "url": "https://jira.example.test/projects/REL"}}
    plans = {"release": {"label": "Release", "provider": "gitlab", "url": "https://gitlab.example.test/example/platform/-/milestones/1"}}
    saved = await test_client.patch(
        shared, json={"profile_configuration": {"backlog_links": backlog, "plan_links": plans}}, headers=mutation(1, "independent_links_create_1234")
    )
    assert saved.status_code == 200, saved.text
    before = (await test_client.get(shared)).json()
    replacement = {**plans["release"], "url": "https://gitlab.example.test/example/platform/-/milestones/2"}
    edited = await test_client.patch(
        shared, json={"profile_configuration": {"plan_links": {"release": replacement}}}, headers=mutation(2, "independent_links_edit_1234")
    )
    assert edited.status_code == 200, edited.text
    after = (await test_client.get(shared)).json()
    assert after["backlog_links"] == link_list(backlog)
    assert after["plan_links"] == link_list({"release": replacement})
    assert after["completion"] == before["completion"]
    removed = await test_client.patch(
        shared, json={"profile_configuration": {"plan_links": {"release": None}}}, headers=mutation(3, "independent_links_remove_1234")
    )
    assert removed.status_code == 200, removed.text
    after = (await test_client.get(shared)).json()
    assert after["plan_links"] == []
    assert after["backlog_links"] == link_list(backlog)
    assert after["completion"] == before["completion"]
