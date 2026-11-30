"""Durable registration/association fences retain unknown outcomes without replay."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from l5_services.api.configuration import view
from l5_services.devops.code_review_configuration import CodeReviewSettings
from l5_services.devops.gitlab_provider import registration_spec, review_capabilities
from l5_services.models.base import Base
from l5_services.models.configuration import Configuration
from l5_services.models.setup import SetupIntent
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.l5_devops_gitlab_setup import GitlabSetup, journal, native_steps, setup_policy


@pytest.fixture
async def setup_case():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        config = Configuration(
            tenant_id="tenant",
            configuration_id="config",
            product_id="product",
            project_id="project",
            service_id="devops",
            relationship_revision="1",
            owner_id="owner",
            current_revision=1,
            handoff_state="linked",
        )
        db.add(config)
        await db.commit()
        version = SimpleNamespace(revision=1, settings={"visibility": "only_me"}, state="ready", gaps=[], inherited_fields=[], hash="hash")
        binding = SimpleNamespace(
            binding_id="binding",
            generation=1,
            configuration_id="config",
            scope=view(config, version)["scope"],
            provider_identity={"account_id": "000000000000", "region": "us-east-1", "role_arn": "arn:aws:iam::000000000000:role/reader"},
            service_id="devops",
            tenant_id="tenant",
            project_id="project",
            connection_ref={"source_connection_id": "aws"},
            native_resource_ref={
                "record_id": "space",
                "record_type": "agent_space",
                "tenant_id": "tenant",
                "project_id": "project",
                "source_connection_id": "aws",
            },
        )
        ref = {
            "tenant_id": "tenant",
            "project_id": "project",
            "source_connection_id": "product",
            "record_type": "repository_commit",
            "record_id": "31",
            "record_revision": "a" * 40,
        }
        body = GitlabSetup(configuration_revision=1, credential_revision=1, repository_ref=ref, acknowledge_credential_export=True)
        spec = registration_spec(
            {"tenant_id": "tenant", "product_id": "product", "project_id": "project", "binding_id": "binding"},
            {"projectId": "31", "projectPath": "team/repo", "instanceIdentifier": "gitlab.example"},
            "https://gitlab.example",
            "credential-revision-one",
        )
        backend = SimpleNamespace(db=db, actor=SimpleNamespace(user_id="owner", org_id="tenant"))
        operation = await journal(backend, config, version, binding, body, "original-setup-key", spec)
        native = Native(spec)
        intent = await db.get(SetupIntent, (config.tenant_id, operation.operation_id))
        yield SimpleNamespace(
            db=db,
            backend=backend,
            config=config,
            version=version,
            binding=binding,
            body=body,
            spec=spec,
            operation=operation,
            native=native,
            intent=intent,
        )
    await engine.dispose()


class Native:
    def __init__(self, spec):
        self.spec, self.registrations, self.associations = spec, [], []
        self.writes, self.lose, self.tamper = [], None, False

    def list_services(self, **kwargs):
        return {"services": self.registrations}

    def get_service(self, **kwargs):
        return {
            "service": self.registrations[0],
            "tags": {"adp-provider-purpose": "devops-code-risk", "adp-provider-fingerprint": "wrong" if self.tamper else self.spec["fingerprint"]},
        }

    def register_service(self, **kwargs):
        assert kwargs["serviceDetails"]["gitlab"]["tokenValue"] == "private-fixture-token"
        self.writes.append("register")
        self.registrations.append(
            {
                "serviceId": "service",
                "serviceType": "gitlab",
                "name": kwargs["name"],
                "additionalServiceDetails": {"gitlab": {"targetUrl": "https://gitlab.example", "tokenType": "personal"}},
            }
        )
        if self.lose == "register":
            raise ConnectionError("lost response")
        return {"serviceId": "service"}

    def list_associations(self, **kwargs):
        return {"associations": self.associations}

    def associate_service(self, **kwargs):
        self.writes.append("associate")
        association = {**kwargs, "associationId": "association", "status": "valid"}
        self.associations.append(association)
        if self.lose == "associate":
            raise ConnectionError("lost response")
        return {"association": association}

    def get_association(self, **kwargs):
        return {"association": self.associations[0]}


async def invoke(case, *, reconcile=False):
    return await native_steps(case.db, case.operation, case.native, case.spec, "private-fixture-token", "space", case.body, reconcile_only=reconcile)


async def test_original_setup_persists_safe_exact_selection_and_never_repeats_success(setup_case):
    case = setup_case
    result = await invoke(case)
    assert result["state"] == "succeeded"
    assert result["selection"]["registration_id"] == "service"
    assert result["selection"]["association_id"] == "association"
    assert result["selection"]["automatic_review"] is False
    assert case.native.associations[0]["capabilities"] == review_capabilities(automatic_review=False, verification_testing=True)
    assert "private-fixture-token" not in json.dumps(result)
    await invoke(case)
    assert case.native.writes == ["register", "associate"]


async def test_registration_response_loss_reconciles_read_only_before_original_association(setup_case):
    case = setup_case
    case.native.lose = "register"
    with pytest.raises(ConnectionError):
        await invoke(case)
    await case.db.refresh(case.operation)
    assert case.operation.state == "registering"
    recovered = await invoke(case, reconcile=True)
    assert recovered["state"] == "registered" and case.native.writes == ["register"]
    case.native.lose = None
    assert (await invoke(case))["state"] == "succeeded"
    assert case.native.writes == ["register", "associate"]


async def test_association_response_loss_reconciles_without_new_native_writes(setup_case):
    case = setup_case
    case.native.lose = "associate"
    with pytest.raises(ConnectionError):
        await invoke(case)
    assert case.operation.state == "associating"
    assert (await invoke(case, reconcile=True))["state"] == "succeeded"
    assert case.native.writes == ["register", "associate"]


async def test_missing_unknown_registration_is_never_recreated(setup_case):
    case = setup_case
    case.native.lose = "register"
    with pytest.raises(ConnectionError):
        await invoke(case)
    case.native.registrations.clear()
    with pytest.raises(HTTPException) as error:
        await invoke(case)
    assert error.value.detail["code"] == "devops_gitlab_registration_outcome_unknown"
    assert case.native.writes == ["register"]


async def test_registration_scope_tag_tamper_prevents_association(setup_case):
    case = setup_case
    case.native.tamper = True
    with pytest.raises(HTTPException) as error:
        await invoke(case)
    assert error.value.detail["code"] == "devops_gitlab_registration_readback_mismatch"
    assert case.native.writes == ["register"]


async def test_alternate_keys_resolve_same_journal_and_changed_setup_is_rejected(setup_case):
    case = setup_case
    duplicate = await journal(case.backend, case.config, case.version, case.binding, case.body, "different-setup-key", case.spec)
    assert duplicate.operation_id == case.operation.operation_id
    changed = case.body.model_copy(update={"verification_testing": False, "review_depth": "static-analysis"})
    with pytest.raises(HTTPException) as error:
        await journal(case.backend, case.config, case.version, case.binding, changed, "different-setup-key", case.spec)
    assert error.value.detail["code"] == "devops_gitlab_setup_selection_changed"


def test_read_only_reconciliation_policy_has_no_create_or_update_authority():
    identity = {"account_id": "000000000000", "region": "us-east-1", "role_arn": "arn:aws:iam::000000000000:role/reader"}
    binding = SimpleNamespace(
        provider_identity=identity,
        service_id="devops",
        tenant_id="tenant",
        project_id="project",
        connection_ref={"source_connection_id": "aws"},
        native_resource_ref={
            "record_id": "space",
            "record_type": "agent_space",
            "tenant_id": "tenant",
            "project_id": "project",
            "source_connection_id": "aws",
        },
    )
    read = json.loads(setup_policy(binding, {"fingerprint": "f" * 64}, datetime.now(UTC) + timedelta(minutes=5), write=False))
    actions = {
        action
        for statement in read["Statement"]
        for action in ([statement["Action"]] if isinstance(statement["Action"], str) else statement["Action"])
    }
    assert actions == {"aidevops:ListServices", "aidevops:GetService", "aidevops:ListAssociations", "aidevops:GetAssociation"}


async def test_inspect_derives_base_and_depth_from_real_selected_mr(monkeypatch):
    import base64
    import hashlib
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from src import l5_devops_gitlab_setup as setup

    ref = {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "product",
        "record_type": "repository_commit",
        "record_id": "31",
        "record_revision": "b" * 40,
    }
    mr = {
        "iid": 4,
        "state": "opened",
        "source_project_id": 31,
        "target_project_id": 31,
        "sha": "b" * 40,
        "diff_refs": {"head_sha": "b" * 40, "base_sha": "a" * 40},
        "target_branch": "main",
        "source_branch": "candidate",
        "web_url": "https://canonical.example/gitlab/team/repo/-/merge_requests/4",
    }
    raw = b"reviews:\n  default:\n    review_depth: verification-testing\n"

    async def read(path, **kwargs):
        if path == "merge_requests/4":
            return mr
        if path == "repository/commits/" + "a" * 40:
            return {"id": "a" * 40}
        if path == "repository/branches/main":
            return {"commit": {"id": "c" * 40}}
        assert path == "repository/files/.aws-code-review.yaml" and kwargs == {"params": {"ref": "c" * 40}}
        return {
            "file_path": ".aws-code-review.yaml",
            "commit_id": "c" * 40,
            "encoding": "base64",
            "size": len(raw),
            "content": base64.b64encode(raw).decode(),
            "blob_id": hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw, usedforsecurity=False).hexdigest(),
        }

    @asynccontextmanager
    async def source(*args):
        yield {"id": 31, "web_url": "https://canonical.example/gitlab/team/repo"}, read, object(), object()

    service = SimpleNamespace(current=AsyncMock(return_value=(object(), SimpleNamespace(revision=1))), binding=AsyncMock())
    monkeypatch.setattr(setup, "DevopsService", lambda _: service)
    monkeypatch.setattr(setup, "gitlab_source", source)
    body = setup.InspectChange(configuration_revision=1, repository_ref=ref, change_number=4)
    result = await setup.inspect_change(object(), "product", "project", "binding", body)
    assert result["base_revision"] == "a" * 40 and result["head_revision"] == "b" * 40
    assert result["review_depth"] == "verification-testing"
    mr["sha"] = "d" * 40
    with pytest.raises(HTTPException) as error:
        await setup.inspect_change(object(), "product", "project", "binding", body)
    assert error.value.detail["code"] == "code_review_candidate_not_selected"


@pytest.mark.parametrize(
    "change,code",
    [
        ("disabled", "configuration_disabled"),
        ("paused", "trigger_paused"),
        ("trigger_pause", "trigger_paused"),
        ("stale", "stale_revision"),
        ("delegated", "not_found"),
    ],
)
async def test_setup_write_preserves_native_gates(setup_case, change, code):
    from src.l5_devops_gitlab_setup import require_setup_write

    case = setup_case
    actor = SimpleNamespace(account_type="human", auth_source="jwt", token_use="access")
    case.version.settings = {"enabled": True, "devops": {}}
    if change == "disabled":
        case.version.settings["enabled"] = False
    elif change == "paused":
        case.version.settings["devops"]["paused"] = True
    elif change == "trigger_pause":
        case.version.settings["devops"]["trigger_policies"] = [{"capability": "release_readiness", "paused": True}]
    elif change == "stale":
        case.version.revision = 2
    else:
        actor.account_type = "service"
    with pytest.raises(HTTPException) as error:
        require_setup_write(actor, case.version, case.body)
    assert error.value.detail["code"] == code


async def test_read_only_reconcile_never_loads_expired_original_gitlab_credential(setup_case, monkeypatch):
    from unittest.mock import AsyncMock

    from src import l5_devops_gitlab_setup as setup

    case = setup_case
    case.native.lose = "associate"
    with pytest.raises(ConnectionError):
        await invoke(case)
    # Reading the retained operation remains possible after its source token
    # expires or AWS rotates it. No token, source GET, or native write occurs.
    credential = AsyncMock(side_effect=AssertionError("Must not reload original token"))
    monkeypatch.setattr(setup, "credential_selection", credential)
    service = SimpleNamespace(
        current=AsyncMock(return_value=(case.config, case.version)),
        binding=AsyncMock(return_value=case.binding),
        selected_provider=AsyncMock(return_value=object()),
        native=lambda _: case.native,
    )
    monkeypatch.setattr(setup, "DevopsService", lambda _: service)
    result = await setup.operate(case.backend, "product", "project", "binding", case.body, "original-setup-key", reconcile_only=True)
    assert result["state"] == "succeeded" and case.native.writes == ["register", "associate"]
    credential.assert_not_called()
    policy = json.loads(service.selected_provider.call_args.kwargs["session_policy"])
    assert all(
        "RegisterService" not in str(statement["Action"]) and "AssociateService" not in str(statement["Action"]) for statement in policy["Statement"]
    )


@pytest.mark.parametrize("region", ["us-east-1", "ap-southeast-7"])
def test_full_native_setup_policy_fits_sts_and_preserves_exact_write_guards(region):
    identity = {"account_id": "000000000000", "region": region, "role_arn": "arn:aws:iam::000000000000:role/reader"}
    binding = SimpleNamespace(
        provider_identity=identity,
        service_id="devops",
        tenant_id="tenant",
        project_id="project",
        connection_ref={"source_connection_id": "aws"},
        native_resource_ref={
            "record_id": "00000000-1111-2222-3333-444444444444",
            "record_type": "agent_space",
            "tenant_id": "tenant",
            "project_id": "project",
            "source_connection_id": "aws",
        },
    )
    expiry = datetime(2030, 1, 2, 3, 4, 5, 999999, tzinfo=UTC)
    policy = setup_policy(binding, {"fingerprint": "f" * 64}, expiry, write=True)
    assert len(policy) <= 2048, "AWS STS rejects oversized session policies before any native operation"
    statements = json.loads(policy)["Statement"]
    actions = {
        action for statement in statements for action in ([statement["Action"]] if isinstance(statement["Action"], str) else statement["Action"])
    }
    assert actions == {
        "aidevops:ListServices",
        "aidevops:GetService",
        "aidevops:ListAssociations",
        "aidevops:GetAssociation",
        "aidevops:RegisterService",
        "aidevops:TagResource",
        "aidevops:AssociateService",
    }
    for statement in statements:
        assert statement["Condition"]["DateLessThan"] == {"aws:CurrentTime": "2030-01-02T03:04:05Z"}
        assert statement["Condition"]["StringEquals"]["aws:RequestedRegion"] == region
    register = next(item for item in statements if item["Action"] == "aidevops:RegisterService")
    tagging = next(item for item in statements if item["Action"] == "aidevops:TagResource")
    associate = next(item for item in statements if item["Action"] == "aidevops:AssociateService")
    assert register["Resource"] == "*"
    assert register["Condition"] == tagging["Condition"]
    assert register["Condition"]["StringEquals"]["aws:RequestTag/adp-provider-fingerprint"] == "f" * 64
    assert register["Condition"]["StringEquals"]["aws:RequestTag/adp-provider-purpose"] == "devops-code-risk"
    assert register["Condition"]["ForAllValues:StringEquals"] == {"aws:TagKeys": ["adp-provider-purpose", "adp-provider-fingerprint"]}
    prefix = f"arn:aws:aidevops:{region}:000000000000"
    assert tagging["Resource"] == prefix + ":service/*"
    assert associate["Resource"] == prefix + ":agentspace/00000000-1111-2222-3333-444444444444"


async def verify_original_setup(case, monkeypatch, *, mutate=None):
    from unittest.mock import AsyncMock

    from src import l5_devops_gitlab_setup as setup

    result = await invoke(case)
    selection = CodeReviewSettings.model_validate(
        {**result["selection"], "repository_ref": {**result["selection"]["repository_ref"], "record_revision": "b" * 40}}
    )
    if mutate:
        mutate(case, selection)
    monkeypatch.setattr(
        setup, "endpoint_metadata", AsyncMock(return_value={"endpoint_url": "https://gitlab.example", "distribution_id": "managed-endpoint"})
    )
    return await setup.verified_setup(
        case.backend,
        "product",
        "project",
        case.binding,
        selection,
        {"id": 31, "path_with_namespace": "team/repo"},
        SimpleNamespace(instance_url="https://canonical.example/gitlab"),
        case.native,
    )


async def test_admission_uses_current_alias_original_scoped_setup_and_native_tags_with_new_candidate(setup_case, monkeypatch):
    case = setup_case
    result = await verify_original_setup(case, monkeypatch)
    assert result == {
        "operation_id": case.operation.operation_id,
        "fingerprint": case.spec["fingerprint"],
        "binding_id": "binding",
        "binding_generation": 1,
        "native_space_id": "space",
        "registration_id": "service",
        "association_id": "association",
        "repository": case.spec["repository"],
        "endpoint": "https://gitlab.example",
        "distribution_id": "managed-endpoint",
    }
    assert case.native.writes == ["register", "associate"]
    assert case.operation.readback_ref["repository_ref"]["record_revision"] == "a" * 40


@pytest.mark.parametrize(
    "change,code",
    [
        ("foreign_host", "code_review_endpoint_unverified"),
        ("foreign_registration", "code_review_setup_unverified"),
        ("forged_fingerprint", "code_review_setup_unverified"),
        ("forged_receipt", "code_review_setup_unverified"),
        ("different_owner", "code_review_setup_unverified"),
        ("new_binding_generation", "code_review_setup_unverified"),
        ("unknown_setup", "code_review_setup_unverified"),
        ("changed_native_tags", "devops_gitlab_registration_readback_mismatch"),
    ],
)
async def test_admission_rejects_copied_or_changed_native_setup_without_mutation(setup_case, monkeypatch, change, code):
    def mutate(case, selected):
        if change == "foreign_host":
            selected.native_endpoint = "https://another-gitlab.example"
        elif change == "foreign_registration":
            selected.registration_id = "copied-service"
        elif change == "forged_fingerprint":
            case.intent.authorization = {**case.intent.authorization, "spec": {**case.spec, "fingerprint": "f" * 64}}
        elif change == "forged_receipt":
            # Retained readback cannot grant authority for an unrelated source.
            case.operation.readback_ref = {**case.operation.readback_ref, "native_endpoint": "https://forged.example"}
        elif change == "different_owner":
            case.backend.actor.user_id = "another-owner"
        elif change == "new_binding_generation":
            case.binding.generation += 1
        elif change == "unknown_setup":
            case.operation.state = "associating"
        else:
            case.native.tamper = True

    with pytest.raises(HTTPException) as error:
        await verify_original_setup(setup_case, monkeypatch, mutate=mutate)
    assert error.value.detail["code"] == code
    assert setup_case.native.writes == ["register", "associate"]
