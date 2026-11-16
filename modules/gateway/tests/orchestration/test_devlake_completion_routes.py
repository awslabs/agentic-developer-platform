"""A protected preview must read both the native verdict and original 44-row artifact."""

import copy
import hashlib
import importlib.util
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.auth.dependencies import get_current_user
from src.orchestration import devlake_completion as completion
from src.orchestration import devlake_completion_routes as http_routes
from src.orchestration import devlake_completion_service as routes
from src.orchestration.compile import plan_hash as accepted_plan_hash
from src.orchestration.models import OrchestrationAcceptedPlan, OrchestrationFlow, OrchestrationNode
from src.orchestration.proposal import LoopProposal
from src.orchestration.repository_evaluation_contract import native_specification
from src.orchestration.repository_evaluation_provider import RepositoryEvidenceProvider, artifact_predicate_outcomes
from src.shared.database import get_db
from src.shared.models.base import Base
from tests.orchestration import test_devlake_completion as native_tests

binding = native_tests.binding

CLOSER = {"id": 51, "login": "completion[bot]", "type": "Bot"}


def closer_metadata(path, app_id):
    if path == "/apps/completion":
        return {"id": app_id, "slug": "completion"}
    if path == "/users/completion[bot]":
        return dict(CLOSER)
    return None


def archive_for(summary):
    raw = json.dumps(summary, sort_keys=True).encode()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("summary.json", raw)
    return raw, archive.getvalue()


def test_original_44_matches_frozen_pilot_and_closure_mapping():
    path = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
    mapping = json.loads(path.read_text())
    assert {row["criterion_id"] for row in mapping["criteria"]} == routes.ORIGINAL_44 | set(routes.SUPPLEMENT_5)
    for row in mapping["criteria"]:
        assert set(row["epic_criteria"]) == (
            routes.SUPPLEMENT_5[row["criterion_id"]]
            if row["story"] == "S14"
            else {epic for epic, stories in routes.EPIC_STORIES.items() if int(row["story"][1:]) in stories}
        )


def test_accepted_mapping_opt_in_changes_plan_hash_without_rehashing_existing_plan():
    path = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json"
    proposal = json.loads(path.read_text())
    proposal["org_id"] = "tenant"
    original = LoopProposal.model_validate(proposal)
    assert "acceptance_mapping" not in original.model_dump(mode="json")
    assert accepted_plan_hash(original) == "283436a45d41161771e5761109aeca9bcee9cf25bc7012533cc9119e5d888136"
    proposal["acceptance_mapping"] = {"source_revision": "a" * 40, "mapping_sha256": "b" * 64}
    accepted = LoopProposal.model_validate(proposal)
    assert accepted.model_dump(mode="json")["acceptance_mapping"] == proposal["acceptance_mapping"]
    assert accepted_plan_hash(accepted) != accepted_plan_hash(original)
    for change in ({"source_revision": "invalid"}, {"mapping_sha256": "invalid"}, {"unknown": "untrusted"}):
        with pytest.raises(ValueError):
            LoopProposal.model_validate({**proposal, "acceptance_mapping": {**proposal["acceptance_mapping"], **change}})


def test_post_verdict_completion_opt_in_preserves_v6_hash_and_requires_two_current_issues():
    source = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json"
    proposal = json.loads(source.read_text())
    proposal["org_id"] = "tenant"
    original = LoopProposal.model_validate(proposal)
    original_hash = accepted_plan_hash(original)
    assert original_hash == "283436a45d41161771e5761109aeca9bcee9cf25bc7012533cc9119e5d888136"
    assert "post_verdict_completion" not in original.model_dump(mode="json")
    closure = next(node for node in proposal["nodes"] if node["address"].endswith("/w03-closure/closure-evidence"))
    targets = [node for node in proposal["nodes"] if node["address"].endswith(("/w02-pilot/release-and-qualify", "/w02-pilot/pilot-evidence"))]
    proposal["post_verdict_completion"] = {
        "kind": "devlake_post_verdict_issue_completion",
        "closure_address": closure["address"],
        "targets": [
            {
                "address": target["address"],
                "repository": target["repository_identity"],
                "provider_repository_id": target["provider_repository_id"],
                "issue_number": int(target["issue_ref"]),
                "requirement_revision": "a" * 64,
            }
            for target in targets
        ],
    }
    with pytest.raises(ValueError, match="post-verdict target differs"):
        LoopProposal.model_validate(proposal)
    for target in targets:
        target["requirement_revision"] = "a" * 64
    admitted = LoopProposal.model_validate(proposal)
    assert accepted_plan_hash(admitted) != original_hash
    assert admitted.model_dump(mode="json")["post_verdict_completion"]["targets"] == proposal["post_verdict_completion"]["targets"]
    for changed in (
        "body_revision",
        "missing_body_revision",
        "repository",
        "repository_id",
        "issue_number",
        "duplicate_target",
        "closure_address",
        "closure_mode",
    ):
        document = copy.deepcopy(proposal)
        entry = document["post_verdict_completion"]["targets"][0]
        if changed == "body_revision":
            entry["requirement_revision"] = "b" * 64
        elif changed == "missing_body_revision":
            next(node for node in document["nodes"] if node["address"] == entry["address"]).pop("requirement_revision")
        elif changed == "repository":
            entry["repository"] = "foreign/repo"
        elif changed == "repository_id":
            entry["provider_repository_id"] += 1
        elif changed == "issue_number":
            entry["issue_number"] += 1
        elif changed == "duplicate_target":
            document["post_verdict_completion"]["targets"][1] = entry
        elif changed == "closure_address":
            document["post_verdict_completion"]["closure_address"] = entry["address"]
        else:
            next(node for node in document["nodes"] if node["address"] == closure["address"])["evaluation"]["acceptance_mode"] = "human"
        with pytest.raises(ValueError, match="post-verdict"):
            LoopProposal.model_validate(document)


@pytest.mark.asyncio
@pytest.mark.parametrize("service_completion", [False, True])
async def test_close_one_persists_intent_then_confirms_independent_readback(monkeypatch, service_completion):
    digest = hashlib.sha256(b"approved requirement").hexdigest()
    target = {"repository": "example/repo", "provider_repository_id": 321, "issue_number": 42, "requirement_revision": digest}
    verified = {
        "native": {"cycle": 2, "accepted_plan_version": 1},
        "accepted_issue_bindings": [target],
        "issue_readback": [{**target, "issue_id": 93, "state": "open"}],
    }
    monkeypatch.setattr(routes, "preview", AsyncMock(return_value=verified))
    monkeypatch.setattr(routes, "resolve_installation_id", AsyncMock(return_value=9))
    monkeypatch.setattr(routes, "lock_current_contract", AsyncMock())
    execution = SimpleNamespace(id="execution", attempts=2, accepted_plan_version=1)
    session = SimpleNamespace(scalar=AsyncMock(side_effect=[None] if service_completion else [execution, None]), add=Mock(), commit=AsyncMock())
    issue = {
        "id": 93,
        "number": 42,
        "repository_url": "https://api.github.com/repos/example/repo",
        "html_url": "https://github.com/example/repo/issues/42",
        "body": "approved requirement",
        "state": "open",
    }
    requests = []
    routes.preview.side_effect = lambda *_args, **_kwargs: {
        **verified,
        "issue_readback": [{**verified["issue_readback"][0], "state": issue["state"]}],
    }

    async def request(binding, method, path, *, token, **kwargs):
        assert binding.provider_repository_id == 321
        assert session.commit.await_count >= 1
        if metadata := closer_metadata(path, 5):
            return SimpleNamespace(json=lambda: metadata)
        requests.append(method)
        if method == "PATCH":
            assert kwargs == {"json": {"state": "closed"}}
            issue["state"] = "closed"
            issue["closed_by"] = dict(CLOSER)
        return SimpleNamespace(json=lambda: dict(issue))

    provider = SimpleNamespace(credentials=AsyncMock(return_value=("token", 5)), repository=AsyncMock(), request=request)
    body = routes.ClosureWrite(
        node_id="node",
        decision_id="decision",
        plan_hash="a" * 64,
        selected={
            "workflow_path": ".github/workflows/insights-poc-finalize.yml",
            "source_revision": "a" * 40,
            "definition_revision": "b" * 40,
            "run_id": 7,
            "run_attempt": 1,
        },
        issue_number=42,
    )
    result = await routes.close_one(session, "org", "flow", body, write_provider=provider, service_completion=service_completion)
    assert result["status"] == "closed" and result["requirement_revision"] == digest
    assert requests == ["GET", "PATCH", "GET"]
    assert session.add.call_args.args[0].status == "succeeded"
    assert session.commit.await_count == 2

    session.scalar.side_effect = [session.add.call_args.args[0]] if service_completion else [execution, session.add.call_args.args[0]]
    if service_completion:
        assert (await routes.close_one(session, "org", "flow", body, write_provider=provider, service_completion=True))["status"] == "replayed"
        assert isinstance(session.add.call_args.args[0], routes.OrchestrationCompletionIntent)
    else:
        with pytest.raises(ValueError, match="not open"):
            await routes.close_one(session, "org", "flow", body, write_provider=provider)
    assert requests == ["GET", "PATCH", "GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize("attribution", ["foreign_actor", "foreign_app", "foreign_bot_id", "missing_actor", "changed_actor"])
async def test_service_close_keeps_unattributable_transition_unknown(monkeypatch, attribution):
    requirement = "accepted"
    target = {
        "repository": "example/repo",
        "provider_repository_id": 321,
        "issue_number": 42,
        "requirement_revision": hashlib.sha256(requirement.encode()).hexdigest(),
    }
    issue = {
        "id": 93,
        "number": 42,
        "repository_url": "https://api.github.com/repos/example/repo",
        "html_url": "https://github.com/example/repo/issues/42",
        "body": requirement,
        "state": "open",
    }
    monkeypatch.setattr(routes, "resolve_installation_id", AsyncMock(return_value=9))
    monkeypatch.setattr(routes, "lock_current_contract", AsyncMock())
    monkeypatch.setattr(
        routes,
        "preview",
        AsyncMock(
            side_effect=lambda *_args, **_kwargs: {
                "native": {"cycle": 2, "accepted_plan_version": 1},
                "accepted_issue_bindings": [target],
                "issue_readback": [{**target, "issue_id": issue["id"], "state": issue["state"]}],
            }
        ),
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=None), add=Mock(), commit=AsyncMock())
    writes = []
    foreign = {"id": 72, "login": "another-actor", "type": "User"}

    def transport(request):
        assert request.headers["Authorization"] == "Bearer controlled-token"
        if request.url.path == "/repos/example/repo":
            return httpx.Response(200, json={"id": 321, "full_name": "example/repo"})
        if metadata := closer_metadata(request.url.path, 6 if attribution == "foreign_app" else 5):
            if attribution == "foreign_bot_id" and request.url.path.startswith("/users/"):
                metadata["id"] += 1
            return httpx.Response(200, json=metadata)
        if request.method == "PATCH":
            writes.append(request.method)
            issue["state"] = "closed"
            issue["closed_by"] = foreign if attribution == "foreign_actor" else dict(CLOSER)
            if attribution == "missing_actor":
                issue.pop("closed_by")
            issue["performed_via_github_app"] = {"id": 5}
        elif issue["state"] == "closed" and attribution == "changed_actor":
            issue["closed_by"] = foreign
        return httpx.Response(200, json=issue)

    body = routes.ClosureWrite(
        node_id="node",
        decision_id="decision",
        plan_hash="a" * 64,
        selected={
            "workflow_path": ".github/workflows/insights-poc-finalize.yml",
            "source_revision": "a" * 40,
            "definition_revision": "b" * 40,
            "run_id": 7,
            "run_attempt": 1,
        },
        issue_number=42,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        provider = routes.EvaluationIssueProvider(client=client)
        provider.credentials = AsyncMock(return_value=("controlled-token", 5))
        with pytest.raises(ValueError, match="not attributable"):
            await routes.close_one(session, "org", "flow", body, write_provider=provider, service_completion=True)
        intent = session.add.call_args.args[0]
        assert intent.status == "unknown" and intent.receipt_ref is None
        assert session.commit.await_count == 2
        session.scalar.return_value = intent
        with pytest.raises(ValueError, match="already attempted"):
            await routes.close_one(session, "org", "flow", body, write_provider=provider, service_completion=True)
    assert writes == ["PATCH"]


@pytest.mark.asyncio
async def test_close_one_refuses_unpinned_requirement_and_ambiguous_write(monkeypatch):
    target = {"repository": "example/repo", "provider_repository_id": 321, "issue_number": 42}
    verified = {"native": {"cycle": 2}, "accepted_issue_bindings": [target], "issue_readback": [{**target, "issue_id": 93, "state": "open"}]}
    monkeypatch.setattr(routes, "preview", AsyncMock(return_value=verified))
    session = SimpleNamespace(scalar=AsyncMock(), add=Mock(), commit=AsyncMock())
    body = routes.ClosureWrite(
        node_id="node",
        decision_id="decision",
        plan_hash="a" * 64,
        selected={
            "workflow_path": ".github/workflows/insights-poc-finalize.yml",
            "source_revision": "a" * 40,
            "definition_revision": "b" * 40,
            "run_id": 7,
            "run_attempt": 1,
        },
        issue_number=42,
    )
    with pytest.raises(ValueError, match="not pinned"):
        await routes.close_one(session, "org", "flow", body)
    session.add.assert_not_called()
    target["requirement_revision"] = hashlib.sha256(b"approved requirement").hexdigest()
    verified["issue_readback"][0]["requirement_revision"] = target["requirement_revision"]
    session.scalar.side_effect = [SimpleNamespace(id="execution", attempts=1), None]
    monkeypatch.setattr(routes, "resolve_installation_id", AsyncMock(return_value=9))
    monkeypatch.setattr(routes, "lock_current_contract", AsyncMock())
    provider = SimpleNamespace(
        credentials=AsyncMock(return_value=("token", 5)),
        repository=AsyncMock(),
        request=AsyncMock(side_effect=httpx.ConnectError("lost response")),
    )
    with pytest.raises(httpx.ConnectError):
        await routes.close_one(session, "org", "flow", body, write_provider=provider)
    assert session.add.call_count == 1 and session.commit.await_count == 2
    assert session.add.call_args.args[0].status == "unknown"
    session.scalar.side_effect = [SimpleNamespace(id="execution", attempts=1), session.add.call_args.args[0]]
    with pytest.raises(ValueError, match="already attempted"):
        await routes.close_one(session, "org", "flow", body, write_provider=provider)
    assert provider.request.await_count == 1


@pytest.mark.asyncio
async def test_native_service_intent_persists_across_sessions_without_worker_execution(monkeypatch):
    from src.orchestration.models import OrchestrationCompletionIntent, OrchestrationDecision, OrchestrationExecution

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            flow = OrchestrationFlow(org_id="tenant", slug="example", title="Test", execution_paused=False, state="running")
            session.add(flow)
            await session.flush()
            node = OrchestrationNode(
                org_id="tenant",
                flow_id=flow.id,
                epic_ref="epic",
                wave_ref="wave",
                node_ref="eval",
                kind="eval",
                state="passed",
                title="Evaluation",
                attempts=1,
            )
            session.add(node)
            await session.flush()
            decision = OrchestrationDecision(
                org_id="tenant",
                flow_id=flow.id,
                node_id=node.id,
                kind="result_observed",
                actor_id="system:repository-evaluation",
                actor_role="service",
                actor_kind="service",
                reason="{}",
            )
            session.add(decision)
            await session.flush()
            session.add(
                OrchestrationAcceptedPlan(
                    org_id="tenant", flow_id=flow.id, version=2, plan_document={"nodes": []}, plan_hash="a" * 64, accepted_by_decision_id=decision.id
                )
            )
            await session.commit()
            assert not list(await session.scalars(select(OrchestrationExecution).where(OrchestrationExecution.node_id == node.id)))
        body = routes.ClosureWrite(
            node_id=node.id,
            decision_id=decision.id,
            plan_hash="a" * 64,
            selected={
                "workflow_path": ".github/workflows/insights-poc-finalize.yml",
                "source_revision": "a" * 40,
                "definition_revision": "b" * 40,
                "run_id": 31,
                "run_attempt": 1,
            },
            issue_number=31,
        )
        requirement = "approved requirement"
        digest = hashlib.sha256(requirement.encode()).hexdigest()
        target = {"repository": "example/repo", "provider_repository_id": 321, "issue_number": 31, "requirement_revision": digest}
        issue = {
            "id": 95,
            "number": 31,
            "repository_url": "https://api.github.com/repos/example/repo",
            "html_url": "https://github.com/example/repo/issues/31",
            "body": requirement,
            "state": "open",
        }

        async def readback(*_args, **kwargs):
            assert kwargs["require_service"] is True
            return {
                "native": {"cycle": 1, "accepted_plan_version": 2},
                "accepted_issue_bindings": [target],
                "issue_readback": [{**target, "issue_id": 95, "state": issue["state"]}],
            }

        writes = []

        async def request(_binding, method, _path, *, token, **_kwargs):
            if metadata := closer_metadata(_path, 1):
                return SimpleNamespace(json=lambda: metadata)
            if method == "PATCH":
                writes.append(method)
                issue["state"] = "closed"
                issue["closed_by"] = dict(CLOSER)
            return SimpleNamespace(json=lambda: dict(issue))

        provider = SimpleNamespace(credentials=AsyncMock(return_value=("token", 1)), repository=AsyncMock(), request=request)
        monkeypatch.setattr(routes, "preview", readback)
        monkeypatch.setattr(routes, "resolve_installation_id", AsyncMock(return_value=42))
        async with factory() as first:
            assert (await routes.close_one(first, "tenant", flow.id, body, write_provider=provider, service_completion=True))["status"] == "closed"
        async with factory() as second:
            assert (await routes.close_one(second, "tenant", flow.id, body, write_provider=provider, service_completion=True))["status"] == "replayed"
            rows = list(await second.scalars(select(OrchestrationCompletionIntent)))
            assert len(rows) == 1 and rows[0].status == "succeeded"
            assert rows[0].decision_id == decision.id and rows[0].accepted_plan_version == 2
        assert writes == ["PATCH"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_service_completion_replays_only_its_own_verified_action(monkeypatch):
    digest = hashlib.sha256(b"approved requirement").hexdigest()
    target = {"repository": "example/repo", "provider_repository_id": 321, "issue_number": 42, "requirement_revision": digest}
    verified = {
        "native": {"cycle": 2, "accepted_plan_version": 1},
        "accepted_issue_bindings": [target],
        "issue_readback": [{**target, "issue_id": 93, "state": "closed"}],
    }
    monkeypatch.setattr(routes, "preview", AsyncMock(return_value=verified))
    body = routes.ClosureWrite(
        node_id="node",
        decision_id="decision",
        plan_hash="a" * 64,
        selected={
            "workflow_path": ".github/workflows/insights-poc-finalize.yml",
            "source_revision": "a" * 40,
            "definition_revision": "b" * 40,
            "run_id": 7,
            "run_attempt": 1,
        },
        issue_number=42,
    )
    previous = SimpleNamespace(
        org_id="org",
        flow_id="flow",
        node_id="node",
        decision_id="decision",
        cycle=2,
        accepted_plan_hash="a" * 64,
        accepted_plan_version=1,
        repository="example/repo",
        provider_repository_id=321,
        issue_number=42,
        requirement_revision=digest,
        issue_id=93,
        status="unknown",
        receipt_ref=None,
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=previous), add=Mock())
    with pytest.raises(ValueError, match="already attempted"):
        await routes.close_one(session, "org", "flow", body, service_completion=True)
    session.add.assert_not_called()
    assert routes.preview.await_args.kwargs["require_service"] is True
    previous.status = "succeeded"
    previous.receipt_ref = "github/issues/42"
    previous.accepted_plan_version = 2
    with pytest.raises(ValueError, match="already attempted"):
        await routes.close_one(session, "org", "flow", body, service_completion=True)
    previous.accepted_plan_version = 1
    assert (await routes.close_one(session, "org", "flow", body, service_completion=True))["status"] == "replayed"
    previous.requirement_revision = "f" * 64
    with pytest.raises(ValueError, match="already attempted"):
        await routes.close_one(session, "org", "flow", body, service_completion=True)


@pytest.mark.asyncio
async def test_accepted_completion_targets_reject_changed_plan_and_bindings(binding, monkeypatch):
    node, plan, _, _, _, _, session = binding
    proposal_path = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json"
    proposal = json.loads(proposal_path.read_text())
    closure = next(row for row in proposal["nodes"] if row["address"].endswith("/w03-closure/closure-evidence"))
    pilot = next(row for row in proposal["nodes"] if row["address"].endswith("/w02-pilot/pilot-evidence"))
    plan.plan_document = proposal
    plan.superseded_at = None
    plan.accepted_by_decision_id = "approved"
    specification = completion.accepted_evaluation.return_value[1]
    proposal["org_id"] = "tenant"
    plan.plan_hash = accepted_plan_hash(LoopProposal.model_validate(proposal))
    monkeypatch.setattr(routes, "accepted_evaluation", AsyncMock(return_value=(plan, specification, closure["address"])))
    with pytest.raises(ValueError, match="post-verdict service operation is not accepted"):
        await routes.accepted_completion_targets(session, node, plan.plan_hash, require_service=True)
    targets = await routes.accepted_completion_targets(session, node, plan.plan_hash)
    assert {target["issue_number"] for target in targets} == {8894, 9111}
    assert all(target["accepted_plan_revision"] != plan.plan_hash for target in targets)
    for field, value in (("repository_identity", "foreign/repo"), ("issue_ref", "0"), ("provider_repository_id", 123)):
        original = pilot[field]
        pilot[field] = value
        with pytest.raises(ValueError):
            await routes.accepted_completion_targets(session, node, plan.plan_hash)
        pilot[field] = original
    original_issue = pilot["issue_ref"]
    pilot["issue_ref"] = "9112"
    with pytest.raises(ValueError, match="plan has changed"):
        await routes.accepted_completion_targets(session, node, plan.plan_hash)
    pilot["issue_ref"] = original_issue
    plan.superseded_at = "now"
    with pytest.raises(ValueError, match="plan has changed"):
        await routes.accepted_completion_targets(session, node, plan.plan_hash)
    plan.superseded_at = None
    with pytest.raises(ValueError, match="plan has changed"):
        await routes.accepted_completion_targets(session, node, "f" * 64)


@pytest.mark.asyncio
async def test_service_completion_requires_exact_opt_in_accepted_plan(binding, monkeypatch):
    node, plan, _, _, _, _, session = binding
    source = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json"
    proposal = json.loads(source.read_text())
    proposal["org_id"] = "tenant"
    closure = next(row for row in proposal["nodes"] if row["address"].endswith("/w03-closure/closure-evidence"))
    targets = [row for row in proposal["nodes"] if row["address"].endswith(("/w02-pilot/pilot-evidence", "/w02-pilot/release-and-qualify"))]
    for row in targets:
        row["requirement_revision"] = "d" * 64
    proposal["post_verdict_completion"] = {
        "kind": "devlake_post_verdict_issue_completion",
        "closure_address": closure["address"],
        "targets": [
            {
                "address": row["address"],
                "repository": row["repository_identity"],
                "provider_repository_id": row["provider_repository_id"],
                "issue_number": int(row["issue_ref"]),
                "requirement_revision": row["requirement_revision"],
            }
            for row in targets
        ],
    }
    plan.plan_document = proposal
    plan.plan_hash = accepted_plan_hash(LoopProposal.model_validate(proposal))
    plan.accepted_by_decision_id = "approved"
    plan.superseded_at = None
    specification = completion.accepted_evaluation.return_value[1]
    monkeypatch.setattr(routes, "accepted_evaluation", AsyncMock(return_value=(plan, specification, closure["address"])))
    admitted = await routes.accepted_completion_targets(session, node, plan.plan_hash, require_service=True)
    assert {row["issue_number"] for row in admitted} == {8894, 9111}
    assert all(row["requirement_revision"] == "d" * 64 for row in admitted)
    proposal["post_verdict_completion"]["targets"][0]["requirement_revision"] = "e" * 64
    with pytest.raises(ValueError):
        await routes.accepted_completion_targets(session, node, plan.plan_hash, require_service=True)


@pytest.mark.asyncio
async def test_release_successor_targets_follow_accepted_dependency_and_body_revision(binding, monkeypatch):
    node, plan, _, _, _, _, session = binding
    source = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json"
    proposal = json.loads(source.read_text())
    proposal["org_id"] = "tenant"
    release = next(row for row in proposal["nodes"] if row["address"].endswith("/release-and-qualify"))
    pilot = next(row for row in proposal["nodes"] if row["address"].endswith("/pilot-evidence"))
    closure = next(row for row in proposal["nodes"] if row["address"].endswith("/closure-evidence"))
    previous = release["address"]
    release["address"] = previous.replace("release-and-qualify", "release-and-qualify-successor")
    for edge in proposal["edges"]:
        for field in ("from_address", "to_address"):
            if edge[field] == previous:
                edge[field] = release["address"]
    for row in (release, pilot):
        row["requirement_revision"] = "d" * 64
    proposal["post_verdict_completion"] = {
        "kind": "devlake_post_verdict_issue_completion",
        "closure_address": closure["address"],
        "targets": [
            {
                "address": row["address"],
                "repository": row["repository_identity"],
                "provider_repository_id": row["provider_repository_id"],
                "issue_number": int(row["issue_ref"]),
                "requirement_revision": row["requirement_revision"],
            }
            for row in (release, pilot)
        ],
    }
    accepted = LoopProposal.model_validate(proposal)
    plan.plan_document = proposal
    plan.plan_hash = accepted_plan_hash(accepted)
    plan.accepted_by_decision_id = "approved"
    plan.superseded_at = None
    specification = completion.accepted_evaluation.return_value[1]
    monkeypatch.setattr(routes, "accepted_evaluation", AsyncMock(return_value=(plan, specification, closure["address"])))
    targets = await routes.accepted_completion_targets(session, node, plan.plan_hash, require_service=True)
    assert {target["issue_number"] for target in targets} == {8894, 9111}
    assert all(target["requirement_revision"] == "d" * 64 for target in targets)
    assert all(target["accepted_plan_revision"] != plan.plan_hash for target in targets)
    for fault in ("missing-edge", "wrong-revision", "stale-body", "unrelated-issue", "arbitrary-target", "foreign-repository"):
        altered = copy.deepcopy(proposal)
        if fault == "missing-edge":
            altered["edges"] = [
                edge for edge in altered["edges"] if not (edge["from_address"] == release["address"] and edge["to_address"] == pilot["address"])
            ]
        elif fault == "wrong-revision":
            altered["post_verdict_completion"]["targets"][0]["requirement_revision"] = "e" * 64
        elif fault == "stale-body":
            next(row for row in altered["nodes"] if row["address"] == release["address"])["requirement_revision"] = "e" * 64
        elif fault == "unrelated-issue":
            altered["post_verdict_completion"]["targets"][0]["issue_number"] = 9730
        elif fault == "arbitrary-target":
            altered["post_verdict_completion"]["targets"][0]["address"] = previous
        else:
            altered["nodes"] = [row for row in altered["nodes"] if row["address"] != release["address"]] + [
                {**release, "repository_identity": "foreign/repo"}
            ]
        with pytest.raises(ValueError, match="post-verdict"):
            LoopProposal.model_validate(altered)
        plan.plan_document = altered
        with pytest.raises(ValueError):
            await routes.accepted_completion_targets(session, node, plan.plan_hash, require_service=True)
    plan.plan_document = proposal
    plan.superseded_at = "superseded"
    with pytest.raises(ValueError, match="plan has changed"):
        await routes.accepted_completion_targets(session, node, plan.plan_hash, require_service=True)


@pytest.mark.asyncio
async def test_protected_preview_checks_native_ledger_and_original_44_with_scoped_transport(binding, monkeypatch, tmp_path):
    node, plan, selected, _, receipt, decision, session = binding
    mapping_path = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
    mapping = json.loads(mapping_path.read_text())
    proposal_path = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json"
    proposal = json.loads(proposal_path.read_text())
    closure = next(row for row in proposal["nodes"] if row["address"].endswith("/w03-closure/closure-evidence"))
    plan.plan_document = proposal
    proposal["org_id"] = "tenant"
    plan.plan_hash = accepted_plan_hash(LoopProposal.model_validate(proposal))
    receipt["accepted_plan_hash"] = plan.plan_hash
    plan.superseded_at = None
    plan.accepted_by_decision_id = "approved"
    specification = completion.accepted_evaluation.return_value[1]
    monkeypatch.setattr(routes, "accepted_evaluation", AsyncMock(return_value=(plan, specification, closure["address"])))
    source = Path(__file__).resolve().parents[4] / "modules/insights/poc/devlake/verify_campaign.py"
    module_spec = importlib.util.spec_from_file_location("closure_envelope_producer", source)
    producer = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(producer)
    component_digests = {name: "d" * 64 for name in producer.COMPONENTS}
    original = {
        "criteria": {row["criterion_id"]: {"outcome": "pass", "evidence_ref": "controlled"} for row in mapping["criteria"]},
        "scope": "live-evidence-evaluation",
        "phase": "closure",
        "status": "pass",
        "independent_verification": "confirmed",
        "required_passed": 49,
        "required_failed": 0,
        "required_skipped": 0,
        "required_not_run": 0,
        "source_revision": selected["source_revision"],
        "definition_revision": selected["definition_revision"],
        "dispatch_revision": "c" * 40,
        "gateway_revision": selected["source_revision"],
        "run_id": str(selected["run_id"]),
        "run_attempt": str(selected["run_attempt"]),
        "component_digests": component_digests,
        "pilot": {
            "source_revision": "f" * 40,
            "definition_revision": selected["definition_revision"],
            "run_id": "123",
            "run_attempt": "1",
            "component_digests": component_digests,
        },
        "s08": {
            "source_revision": selected["source_revision"],
            "definition_revision": selected["definition_revision"],
            "run_id": "201",
            "run_attempt": "1",
            "component_digests": component_digests,
        },
        "unresolved_operations": [],
        "human_interventions": 0,
        "authority_snapshot_valid": True,
        "requirements_snapshot_matches": True,
        "cleanup_status": "confirmed",
        "decision_authority": "accepted-rubric-delegated-review",
        "business_adoption_authorized": False,
    }
    closure_selected = {**selected, "run_id": str(selected["run_id"]), "run_attempt": str(selected["run_attempt"]), "dispatch_revision": "c" * 40}
    summary = producer.native_closure_envelope(original, mapping, closure_selected, "devlake-closure-301-1")
    monkeypatch.syspath_prepend(str(source.parent))
    monkeypatch.syspath_prepend(str(source.parents[4]))
    import closure_receipt
    from modules.insights.tests.devlake_poc.test_closure_campaign import PrivateStore

    store = PrivateStore()
    for directory in (tmp_path / "publisher", tmp_path / "consumer"):
        campaign = directory / "controlled-campaign"
        campaign.mkdir(parents=True, mode=0o700)
        manifest = campaign / "manifest.json"
        manifest.write_text(json.dumps({**original["pilot"], "campaign_id": "controlled-campaign"}))
        manifest.chmod(0o600)
    issued = tmp_path / "publisher" / "summary.json"
    issued.write_text(json.dumps(summary))
    issued.chmod(0o600)
    store.lose_ack = True
    stored_digest = closure_receipt.publish(
        store,
        issued.parent,
        "controlled-campaign",
        original["pilot"]["source_revision"],
        issued,
        selected["source_revision"],
        selected=closure_selected,
        plan=mapping,
    )
    restored, restored_digest = closure_receipt.verify(
        store,
        tmp_path / "consumer",
        "controlled-campaign",
        original["pilot"]["source_revision"],
        selected["source_revision"],
        selected=closure_selected,
        plan=mapping,
    )
    assert restored_digest == stored_digest and restored == summary
    summary = restored
    assert set(summary["criteria"]) == routes.ORIGINAL_44 | set(routes.SUPPLEMENT_5) | set(routes.EPIC_STORIES) | {"EC-11"}
    native_spec = completion.accepted_evaluation.return_value[1]
    outcomes = artifact_predicate_outcomes(
        native_spec.workflows[0].artifacts[0], summary, selected["source_revision"], selected["definition_revision"], 301, 1
    )
    assert len(outcomes) == 25 and all(item["passed"] for item in outcomes)
    metadata = {"id": 202, "name": "devlake-closure-301-1", "expired": False, "workflow_run": {"id": 301, "head_sha": "c" * 40}}
    requested = []
    payload = None
    archive = None
    issue_failure = None
    issue_requests = 0

    def set_artifact(document):
        nonlocal payload, archive
        payload, archive = archive_for(document)
        receipt["workflows"][0]["artifacts"][0]["sha256"] = hashlib.sha256(payload).hexdigest()
        receipt["workflows"][0]["artifacts"][0]["digest"] = hashlib.sha256(archive).hexdigest()
        metadata["digest"] = "sha256:" + hashlib.sha256(archive).hexdigest()
        decision.reason = json.dumps({"action": "repository_evaluation", "receipt": receipt})

    def transport(request):
        nonlocal issue_requests
        requested.append(str(request.url))
        if request.url.path.endswith("/artifacts/202"):
            return httpx.Response(200, json=metadata)
        if request.url.path.endswith("/artifacts/202/zip"):
            return httpx.Response(200, content=archive)
        if request.url.path == "/repos/aws-e/adp":
            return httpx.Response(200, json={"id": native_spec.runner.repository_id + (issue_failure == "repository"), "full_name": "aws-e/adp"})
        if request.url.path.startswith("/repos/aws-e/adp/issues/"):
            issue_requests += 1
            number = int(request.url.path.rsplit("/", 1)[-1])
            if issue_failure == "missing":
                return httpx.Response(404)
            issue = {
                "id": number + 10000,
                "number": number,
                "state": "closed" if issue_failure == "drift" and issue_requests > 2 else "open",
                "repository_url": "https://api.github.com/repos/aws-e/adp",
                "html_url": f"https://github.com/aws-e/adp/issues/{number}",
                "body": "changed" if issue_failure == "body_drift" and issue_requests > 2 else "accepted",
                "updated_at": "2026-11-02T00:00:01Z" if issue_failure == "time_drift" and issue_requests > 2 else "2026-11-02T00:00:00Z",
            }
            if issue_failure == "foreign":
                issue["html_url"] = f"https://github.com/another/repo/issues/{number}"
            if issue_failure == "replayed":
                issue["number"] = 123
            if issue_failure == "invalid_body":
                issue["body"] = 123
            if issue_failure == "missing_time":
                issue.pop("updated_at")
            return httpx.Response(200, json=issue)
        return httpx.Response(404)

    set_artifact(summary)
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as external:
        provider = RepositoryEvidenceProvider(client=external)
        monkeypatch.setattr(provider, "token", AsyncMock(return_value="controlled-test-token"))
        monkeypatch.setattr(routes, "RepositoryEvidenceProvider", lambda: provider)
        monkeypatch.setattr(routes, "resolve_installation_id", AsyncMock(return_value=101))
        monkeypatch.setattr(http_routes.AccessControl, "check_permission", AsyncMock(return_value=None))
        user = SimpleNamespace(org_id="tenant")
        app = FastAPI()
        app.include_router(http_routes.router, prefix="/orchestration")
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_db] = lambda: session
        body = {"node_id": "node", "decision_id": "decision", "plan_hash": plan.plan_hash, "selected": selected}
        session.scalar.side_effect = [node, decision]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            response = await client.post("/orchestration/flows/flow/devlake-completion/preview", json=body)
            assert response.status_code == 200, response.text
            assert {target["issue_number"] for target in response.json()["accepted_issue_bindings"]} == {8894, 9111}
            assert all(len(target["accepted_plan_revision"]) == 64 for target in response.json()["accepted_issue_bindings"])
            assert {issue["issue_number"] for issue in response.json()["issue_readback"]} == {8894, 9111}
            assert all(issue["state"] == "open" for issue in response.json()["issue_readback"])
            assert all("body" not in issue for issue in response.json()["issue_readback"])
            assert response.json()["original_44_artifact_sha256"] == hashlib.sha256(payload).hexdigest()
            assert response.json()["native"]["decision_id"] == decision.id
            assert response.json()["completion"] == "pending"
            assert len(requested) == 7
            assert sum("/actions/artifacts/202" in url for url in requested) == 2
            assert sum("/issues/" in url for url in requested) == 4

            for failure in ("repository", "missing", "foreign", "replayed", "drift", "body_drift", "time_drift", "invalid_body", "missing_time"):
                issue_failure = failure
                issue_requests = 0
                session.scalar.side_effect = [node, decision]
                failed = await client.post("/orchestration/flows/flow/devlake-completion/preview", json=body)
                assert failed.status_code == 409, (failure, failed.text)
                assert "controlled-test-token" not in failed.text
            issue_failure = None

            for change in ("missing", "not-run", "epic", "mapped", "s14-missing", "s14-fail", "s14-epic", "dispatch", "foreign", "stale", "native"):
                set_artifact(summary)
                metadata["workflow_run"]["id"] = 301
                metadata["workflow_run"]["head_sha"] = "c" * 40
                if change == "missing":
                    altered = {**summary, "criteria": dict(summary["criteria"])}
                    altered["criteria"].pop(next(iter(altered["criteria"])))
                    set_artifact(altered)
                elif change == "not-run":
                    altered = {**summary, "criteria": dict(summary["criteria"])}
                    altered["criteria"]["S08-AC-01"] = {"outcome": "not-run"}
                    set_artifact(altered)
                elif change == "epic":
                    altered = {**summary, "criteria": dict(summary["criteria"])}
                    altered["criteria"]["EC-10"] = {"outcome": "not-run"}
                    set_artifact(altered)
                elif change == "mapped":
                    altered = {**summary, "criteria": dict(summary["criteria"])}
                    altered["criteria"]["S02-AC-01"] = {"outcome": "not-run"}
                    set_artifact(altered)
                elif change in ("s14-missing", "s14-fail", "s14-epic"):
                    altered = {**summary, "criteria": dict(summary["criteria"])}
                    if change == "s14-missing":
                        altered["criteria"].pop("S14-AC-04")
                    elif change == "s14-fail":
                        altered["criteria"]["S14-AC-05"] = {"outcome": "fail"}
                    else:
                        altered["criteria"]["EC-11"] = {"outcome": "not-run"}
                    set_artifact(altered)
                elif change == "dispatch":
                    metadata["workflow_run"]["head_sha"] = "d" * 40
                elif change == "foreign":
                    metadata["workflow_run"]["id"] = 999
                elif change == "stale":
                    receipt["workflows"][0]["artifacts"][0]["sha256"] = "0" * 64
                    decision.reason = json.dumps({"action": "repository_evaluation", "receipt": receipt})
                else:
                    decision.reason = json.dumps({"action": "repository_evaluation", "receipt": {**receipt, "cycle": 4}})
                session.scalar.side_effect = [node, decision]
                response = await client.post("/orchestration/flows/flow/devlake-completion/preview", json=body)
                assert response.status_code == 409, (change, response.text)
            metadata["workflow_run"]["id"] = 301
            set_artifact(summary)
            session.scalar.side_effect = [None]
            assert (await client.post("/orchestration/flows/flow/devlake-completion/preview", json=body)).status_code == 409


def test_pilot_envelope_matches_exact_46_native_predicates(monkeypatch):
    root = Path(__file__).resolve().parents[4]
    mapping = json.loads((root / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_text())
    proposal = json.loads((root / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json").read_text())
    pilot_node = next(node for node in proposal["nodes"] if node["address"].endswith("/pilot-evidence"))
    source = root / "modules/insights/poc/devlake/verify_campaign.py"
    module_spec = importlib.util.spec_from_file_location("pilot_envelope_producer", source)
    producer = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(producer)
    selected = {"source_revision": "a" * 40, "definition_revision": "b" * 40, "dispatch_revision": "c" * 40, "run_id": "301", "run_attempt": "1"}
    criteria = {row["criterion_id"]: {"outcome": "pass"} for row in mapping["criteria"] if row["story"] != "S08"}
    assert len(criteria) == 46
    summary = {
        **selected,
        "criteria": criteria,
        "scope": "live-evidence-evaluation",
        "phase": "pilot",
        "status": "pass",
        "independent_verification": "confirmed",
        "gateway_revision": selected["source_revision"],
        "required_passed": 46,
        "required_failed": 0,
        "required_skipped": 0,
        "required_not_run": 0,
        "human_interventions": 0,
        "unresolved_operations": [],
        "authority_snapshot_valid": True,
        "requirements_snapshot_matches": True,
        "live_profile_contract_verified": True,
        "unattended": {"resume_qualified": True, "repair_qualified": True},
        "recovery_scenario": {"scenario_id": "SCN-02", "outcome": "pass"},
        "component_digests": {name: "d" * 64 for name in producer.COMPONENTS},
    }
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.syspath_prepend(str(root / "modules/insights/poc/devlake"))
    from modules.insights.tests.devlake_poc.test_s07 import provider_fixture
    from provider_evidence import selection_digest

    selected["provider_selection"], _ = provider_fixture(selected["source_revision"], selected["run_id"], selected["run_attempt"])
    summary["provider_evidence_verified"] = True
    summary["provider_revisions_digest"] = selection_digest(selected["provider_selection"], selected["source_revision"])
    assert producer.native_pilot_artifact(summary, selected, "devlake-pilot-301-1", mapping)
    expected = native_specification(pilot_node["evaluation"]).workflows[0].artifacts[0]
    outcomes = artifact_predicate_outcomes(expected, summary, selected["source_revision"], selected["definition_revision"], 301, 1)
    assert len(outcomes) > 41 and all(item["passed"] for item in outcomes)


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [False, True])
async def test_close_one_uses_scoped_native_issue_transport_and_refuses_drift(monkeypatch, drift):
    from src.orchestration.evaluation_issue_provider import EvaluationIssueProvider

    digest = hashlib.sha256(b"accepted").hexdigest()
    target = {"repository": "example/repo", "provider_repository_id": 321, "issue_number": 42, "requirement_revision": digest}
    monkeypatch.setattr(
        routes,
        "preview",
        AsyncMock(
            return_value={
                "native": {"cycle": 2},
                "accepted_issue_bindings": [target],
                "issue_readback": [{**target, "issue_id": 93, "state": "open"}],
            }
        ),
    )
    monkeypatch.setattr(routes, "resolve_installation_id", AsyncMock(return_value=9))
    monkeypatch.setattr(routes, "lock_current_contract", AsyncMock())
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[SimpleNamespace(id="execution", attempts=2), None]),
        add=Mock(),
        commit=AsyncMock(),
    )
    issue = {
        "id": 93,
        "number": 42,
        "repository_url": "https://api.github.com/repos/example/repo",
        "html_url": "https://github.com/example/repo/issues/42",
        "body": "accepted",
        "state": "open",
    }
    methods = []
    routes.preview.side_effect = lambda *_args, **_kwargs: {
        **routes.preview.return_value,
        "issue_readback": [{**routes.preview.return_value["issue_readback"][0], "state": issue["state"]}],
    }

    def transport(request):
        assert request.headers["Authorization"] == "Bearer controlled-token"
        assert session.commit.await_count >= 1
        methods.append((request.method, request.url.path))
        if metadata := closer_metadata(request.url.path, 5):
            return httpx.Response(200, json=metadata)
        if request.url.path == "/repos/example/repo":
            return httpx.Response(200, json={"id": 321, "full_name": "example/repo"})
        if request.method == "PATCH":
            assert json.loads(request.content) == {"state": "closed"}
            issue["state"] = "closed"
            issue["closed_by"] = dict(CLOSER)
            return httpx.Response(200, json=issue)
        if issue["state"] == "closed" and drift:
            return httpx.Response(200, json={**issue, "body": "changed after write"})
        return httpx.Response(200, json=issue)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        provider = EvaluationIssueProvider(client=client)
        provider.credentials = AsyncMock(return_value=("controlled-token", 5))
        body = routes.ClosureWrite(
            node_id="node",
            decision_id="decision",
            plan_hash="a" * 64,
            selected={
                "workflow_path": ".github/workflows/insights-poc-finalize.yml",
                "source_revision": "a" * 40,
                "definition_revision": "b" * 40,
                "run_id": 7,
                "run_attempt": 1,
            },
            issue_number=42,
        )
        if drift:
            with pytest.raises(ValueError, match="readback differs"):
                await routes.close_one(session, "org", "flow", body, write_provider=provider)
        else:
            assert (await routes.close_one(session, "org", "flow", body, write_provider=provider))["status"] == "closed"
    assert [method for method, _ in methods] == ["GET", "GET", "PATCH", "GET"] + ([] if drift else ["GET", "GET"])
    assert session.add.call_args.args[0].status == ("unknown" if drift else "succeeded")


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt_archive", [False, True])
async def test_close_one_refuses_changed_proof_after_persisting_intent(monkeypatch, corrupt_archive):
    digest = hashlib.sha256(b"approved").hexdigest()
    target = {"repository": "example/repo", "provider_repository_id": 321, "issue_number": 42, "requirement_revision": digest}
    before = {
        "native": {"cycle": 2, "receipt_sha256": "a" * 64},
        "accepted_issue_bindings": [target],
        "issue_readback": [{**target, "issue_id": 93, "state": "open"}],
    }
    proof = AsyncMock(
        side_effect=[before, zipfile.BadZipFile("corrupt") if corrupt_archive else {**before, "native": {"cycle": 2, "receipt_sha256": "b" * 64}}]
    )
    monkeypatch.setattr(routes, "preview", proof)
    lock = AsyncMock()
    monkeypatch.setattr(routes, "lock_current_contract", lock)
    monkeypatch.setattr(routes, "resolve_installation_id", AsyncMock(return_value=9))
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[SimpleNamespace(id="execution", attempts=2), None]),
        add=Mock(),
        commit=AsyncMock(),
    )
    provider = SimpleNamespace(
        credentials=AsyncMock(return_value=("token", 5)),
        repository=AsyncMock(),
        request=AsyncMock(),
    )
    body = routes.ClosureWrite(
        node_id="node",
        decision_id="decision",
        plan_hash="a" * 64,
        selected={
            "workflow_path": ".github/workflows/insights-poc-finalize.yml",
            "source_revision": "a" * 40,
            "definition_revision": "b" * 40,
            "run_id": 7,
            "run_attempt": 1,
        },
        issue_number=42,
    )
    with pytest.raises(zipfile.BadZipFile if corrupt_archive else ValueError, match="corrupt" if corrupt_archive else "changed before write"):
        await routes.close_one(session, "org", "flow", body, write_provider=provider)
    assert proof.await_count == 2
    assert lock.await_count == 1
    assert session.commit.await_count == 2
    assert session.add.call_args.args[0].status == "unknown"
    provider.request.assert_not_awaited()
    provider.repository.assert_not_awaited()


@pytest.mark.asyncio
async def test_close_one_refuses_changed_verdict_after_issue_write(monkeypatch):
    requirement = "approved requirement"
    revision = hashlib.sha256(requirement.encode()).hexdigest()
    target = {"repository": "example/repo", "provider_repository_id": 321, "issue_number": 42, "requirement_revision": revision}
    verified = {
        "native": {"cycle": 2, "receipt_sha256": "a" * 64},
        "accepted_issue_bindings": [target],
        "issue_readback": [{**target, "issue_id": 93, "state": "open"}],
    }
    changed = {
        **verified,
        "native": {"cycle": 2, "receipt_sha256": "b" * 64},
        "issue_readback": [{**verified["issue_readback"][0], "state": "closed"}],
    }
    proof = AsyncMock(side_effect=[verified, verified, changed])
    monkeypatch.setattr(routes, "preview", proof)
    monkeypatch.setattr(routes, "lock_current_contract", AsyncMock())
    monkeypatch.setattr(routes, "resolve_installation_id", AsyncMock(return_value=9))
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[SimpleNamespace(id="execution", attempts=2), None]),
        add=Mock(),
        commit=AsyncMock(),
    )
    issue = {
        "id": 93,
        "number": 42,
        "repository_url": "https://api.github.com/repos/example/repo",
        "html_url": "https://github.com/example/repo/issues/42",
        "body": requirement,
        "state": "open",
    }

    async def request(_binding, method, _path, **_kwargs):
        if metadata := closer_metadata(_path, 5):
            return SimpleNamespace(json=lambda: metadata)
        if method == "PATCH":
            issue["state"] = "closed"
            issue["closed_by"] = dict(CLOSER)
        return SimpleNamespace(json=lambda: dict(issue))

    provider = SimpleNamespace(
        credentials=AsyncMock(return_value=("token", 5)),
        repository=AsyncMock(),
        request=AsyncMock(side_effect=request),
    )
    body = routes.ClosureWrite(
        node_id="node",
        decision_id="decision",
        plan_hash="a" * 64,
        selected={
            "workflow_path": ".github/workflows/insights-poc-finalize.yml",
            "source_revision": "a" * 40,
            "definition_revision": "b" * 40,
            "run_id": 7,
            "run_attempt": 1,
        },
        issue_number=42,
    )
    with pytest.raises(ValueError, match="changed during write"):
        await routes.close_one(session, "org", "flow", body, write_provider=provider)
    assert proof.await_count == 3
    assert issue["state"] == "closed"
    assert session.add.call_args.args[0].status == "unknown"
    assert session.commit.await_count == 2


@pytest.mark.asyncio
async def test_close_one_locks_current_plan_and_node_before_effect():
    from sqlalchemy.dialects import postgresql

    session = SimpleNamespace(
        scalar=AsyncMock(
            side_effect=[
                SimpleNamespace(state="passed"),
                SimpleNamespace(accepted_by_decision_id="decision"),
            ]
        )
    )
    body = routes.ClosureWrite(
        node_id="node",
        decision_id="decision",
        plan_hash="a" * 64,
        selected={
            "workflow_path": ".github/workflows/insights-poc-finalize.yml",
            "source_revision": "a" * 40,
            "definition_revision": "b" * 40,
            "run_id": 7,
            "run_attempt": 1,
        },
        issue_number=42,
    )
    await routes.lock_current_contract(session, "org", "flow", body)
    assert session.scalar.await_count == 2
    queries = [call.args[0] for call in session.scalar.await_args_list]
    assert "FROM orchestration_nodes" in str(queries[0].compile(dialect=postgresql.dialect()))
    assert "FROM orchestration_accepted_plans" in str(queries[1].compile(dialect=postgresql.dialect()))
    for query in queries:
        assert "FOR UPDATE" in str(query.compile(dialect=postgresql.dialect()))
        assert query.get_execution_options()["populate_existing"] is True
    session.scalar.side_effect = [SimpleNamespace(state="passed"), None]
    with pytest.raises(ValueError, match="authority changed"):
        await routes.lock_current_contract(session, "org", "flow", body)
    session.scalar.side_effect = [SimpleNamespace(state="failed"), SimpleNamespace(accepted_by_decision_id="decision")]
    with pytest.raises(ValueError, match="authority changed"):
        await routes.lock_current_contract(session, "org", "flow", body)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["node", "plan", "preview_node"])
async def test_fresh_session_rejects_cached_closure_authority(tmp_path, monkeypatch, changed):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'closure.db'}", poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as observer, factory() as writer:
            node = OrchestrationNode(
                id="node",
                org_id="org",
                flow_id="flow",
                epic_ref="epic",
                wave_ref="wave",
                node_ref="closure",
                kind="eval",
                state="passed",
                attempts=2,
                title="Closure",
            )
            plan = OrchestrationAcceptedPlan(
                id="plan",
                org_id="org",
                flow_id="flow",
                version=1,
                plan_hash="a" * 64,
                plan_document={},
                accepted_by_decision_id="accepted",
            )
            observer.add_all([OrchestrationFlow(id="flow", org_id="org", slug="flow", title="Campaign"), node, plan])
            await observer.commit()
            body = routes.ClosurePreview(
                node_id="node",
                decision_id="decision",
                plan_hash="a" * 64,
                selected={
                    "workflow_path": ".github/workflows/insights-poc-finalize.yml",
                    "source_revision": "a" * 40,
                    "definition_revision": "b" * 40,
                    "run_id": 7,
                    "run_attempt": 1,
                },
            )
            if changed == "plan":
                active = await writer.get(OrchestrationAcceptedPlan, "plan")
                active.accepted_by_decision_id = None
            else:
                active = await writer.get(OrchestrationNode, "node")
                active.state = "failed"
                active.attempts = 3
            await writer.commit()
            assert node.state == "passed" and node.attempts == 2
            assert plan.accepted_by_decision_id == "accepted"
            if changed == "preview_node":
                monkeypatch.setattr(routes, "resolve_installation_id", AsyncMock(return_value=9))

                async def assert_fresh(_session, observed, **_kwargs):
                    assert observed.state == "failed" and observed.attempts == 3
                    raise ValueError("cached node refused")

                monkeypatch.setattr(routes, "read_machine_verdict", assert_fresh)
                with pytest.raises(ValueError, match="cached node refused"):
                    await routes.preview(observer, "org", "flow", body)
            else:
                with pytest.raises(ValueError, match="authority changed"):
                    await routes.lock_current_contract(observer, "org", "flow", body)
                if changed == "node":
                    assert node.state == "failed" and node.attempts == 3
                else:
                    assert plan.accepted_by_decision_id is None
    finally:
        await engine.dispose()
