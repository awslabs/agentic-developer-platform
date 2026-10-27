"""Browser and installed CLI resume the same gateway-backed session."""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from src.auth.dependencies import get_current_user
from src.products.models import ProductOnboardingSession
from src.shared.models.organization import Organization, User
from tests.products.membership import add_team_member
from tests.products.product_resume import assert_resume
from tests.products.test_i01 import HEADERS, REQUEST
from tests.products.test_i04 import GatewayClient

SCRIPT = Path(__file__).parents[2] / "cli/adp-onboard.py"
spec = importlib.util.spec_from_file_location("adp_onboard", SCRIPT)
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


@pytest.fixture
async def member(db_session, app, valid_token_context):
    db_session.add(Organization(id=valid_token_context.org_id, name="Test workspace"))
    db_session.add(
        User(
            id=valid_token_context.user_id,
            org_id=valid_token_context.org_id,
            team_id=valid_token_context.team_id,
            email="member@example.test",
            user_kind="human",
        )
    )
    await add_team_member(db_session, valid_token_context)
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: valid_token_context
    return valid_token_context


@pytest.mark.asyncio
async def test_cli_resumes_ui_session_through_gateway(test_client, db_session, member, tmp_path):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    root = f"/v1/products/{product_id}/projects/{project_id}/onboarding-sessions"
    browser = await test_client.post(
        root,
        json={},
        headers={
            "Idempotency-Key": "browser_onboarding_123",
            "If-Profile-Revision": "1",
        },
    )
    assert browser.status_code == 201, browser.text
    gateway = GatewayClient(test_client, asyncio.get_running_loop())

    async def invoke(*arguments):
        return await asyncio.to_thread(cli.execute, cli.parser().parse_args(arguments), gateway)

    scope = ("--product", product_id, "--project", project_id)
    resumed = (await invoke("resume", *scope, "--revision", "1", "--idempotency-key", "cli_resume_request_123", "--json"))["detail"]
    assert_resume(
        browser.json(), resumed, (await test_client.get(f"{root}/{browser.json()['id']}")).json(), product_id=product_id, project_id=project_id
    )
    directly = (await invoke("resume", *scope, "--session", resumed["id"], "--json"))["detail"]
    assert directly == resumed
    update = tmp_path / "step.json"
    update.write_text(json.dumps({"action": "later", "reason": "Awaiting review"}), encoding="utf-8")
    saved = (
        await invoke(
            "step",
            *scope,
            "--session",
            resumed["id"],
            "--section",
            "financials",
            "--input",
            str(update),
            "--revision",
            "1",
            "--idempotency-key",
            "cli_step_request_123",
            "--json",
        )
    )["detail"]
    assert saved["revision"] == 2 and saved["steps"]["financials"]["reason"] == "Awaiting review"
    browser_reload = await test_client.get(f"{root}/{resumed['id']}")
    assert browser_reload.status_code == 200
    assert_resume(
        saved, browser_reload.json(), (await test_client.get(f"{root}/{resumed['id']}")).json(), product_id=product_id, project_id=project_id
    )
    db_session.expire_all()
    assert (await db_session.get(ProductOnboardingSession, (member.org_id, resumed["id"]))).steps["financials"]["status"] == "later"
    assert (await invoke("resume", *scope, "--session", resumed["id"], "--json"))["detail"] == saved


def test_resume_rejects_changed_scope_revision_or_choices():
    session = {
        "id": "owned-session",
        "tenant_id": "tenant",
        "product_id": "product",
        "project_id": "project",
        "revision": 2,
        "resume_path": "/products/product/projects/project/onboarding-sessions/owned-session",
        "steps": {"financials": {"status": "later"}},
    }
    assert_resume(session, session.copy(), session.copy(), product_id="product", project_id="project")
    for difference in (
        {"id": "duplicate-session"},
        {"revision": 1},
        {"project_id": "foreign-project"},
        {"steps": {"financials": {"status": "not_started"}}},
    ):
        with pytest.raises(AssertionError):
            assert_resume(session, {**session, **difference}, session, product_id="product", project_id="project")


def test_cli_rejects_missing_write_preconditions_and_unsafe_ids():
    parsed = cli.parser().parse_args(["resume", "--product", "x", "--project", "y"])
    with pytest.raises(cli.common.CliError, match="revision"):
        cli.execute(parsed, object())
    parsed = cli.parser().parse_args(["resume", "--product", "..", "--project", "y", "--session", "s"])
    with pytest.raises(cli.common.CliError, match="exact IDs"):
        cli.execute(parsed, object())


def test_cli_is_delivered_by_both_manifests_and_download_allowlist():
    import re

    from src.cli_download.routes import ALLOWED_SCRIPTS, SCRIPT_MEDIA_TYPES

    for name in ("adp", "install.sh"):
        content = (SCRIPT.parent / name).read_text()
        manifest = re.search(r'CLI_FILES="([^"]+)"', content)
        assert manifest and "adp-onboard.py" in manifest.group(1).split()
    assert ALLOWED_SCRIPTS["adp-onboard.py"] == SCRIPT.resolve()
    assert SCRIPT_MEDIA_TYPES["adp-onboard.py"] == "text/x-python"
    manifest = json.loads((SCRIPT.parent / "command-manifest.json").read_text())
    commands = {item["command"] for item in manifest["commands"] if item["helper"] == "adp-onboard.py"}
    assert commands == {"adp onboard start", "adp onboard resume", "adp onboard step", "adp onboard guide"}
