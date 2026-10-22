"""Actions mutations never trust a caller-selected repository or workflow authority."""

import base64
import os
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi import HTTPException

from src.agentauth import actions_routes


@pytest.mark.parametrize("mutate", [False, True])
async def test_authority_keeps_reads_available_while_published_repair_is_unmerged(monkeypatch, mutate):
    from src.orchestration import operations_repair

    caller = SimpleNamespace(tenant_id="org", invocation_id="run-1")
    grant = SimpleNamespace(tenant_id="org")
    execution = {
        "persona": {"S": "operations"},
        "orchestration_node_attempt": {"N": "3"},
        "installation_id": {"N": "123"},
        "source_revision": {"S": "a" * 40},
        "definition_revision": {"S": "b" * 40},
        "default_branch": {"S": "main"},
    }
    runtime = SimpleNamespace(validate_flow=AsyncMock(), store=SimpleNamespace(_read=lambda *_: execution))
    issued = SimpleNamespace(node_id="node", plan_version=11, repository="owner/repo")
    session = SimpleNamespace(commit=AsyncMock())

    @asynccontextmanager
    async def session_factory():
        yield session

    async def revisions(_session, **kwargs):
        if kwargs["require_merged"]:
            raise operations_repair.RepairMergeRequiredError("operations_repair_merge_required")
        return kwargs["pins"]

    monkeypatch.setattr(actions_routes, "get_session_factory", lambda: session_factory)
    monkeypatch.setattr(actions_routes, "_authenticated", AsyncMock(return_value=(None, caller, {}, grant)))
    monkeypatch.setattr(actions_routes, "authorize_worker_credential", AsyncMock(return_value=SimpleNamespace(provider_repository_id=789)))
    for method in ("authorize_operations_grant", "authorize_actions_read_grant"):
        monkeypatch.setattr(actions_routes, method, AsyncMock(return_value=issued))
    monkeypatch.setattr(actions_routes, "current_claim_generation", AsyncMock(return_value=1))
    claim = AsyncMock()
    monkeypatch.setattr(actions_routes, "require_current_claim", claim)
    monkeypatch.setattr(operations_repair, "repair_revisions", revisions)
    if mutate:
        with pytest.raises(actions_routes.OperationRefusedError, match="operations_repair_merge_required"):
            await actions_routes._authority(None, runtime, mutate=True)
        claim.assert_awaited_once()
    else:
        assert (await actions_routes._authority(None, runtime, mutate=False))[2] == execution
        claim.assert_not_awaited()


@pytest.fixture(params=[base64.b64encode, base64.encodebytes], ids=["single-line", "github-wrapped"])
def broker(monkeypatch, request):
    issued = SimpleNamespace(
        workflow_allowlist={"deploy.yml"},
        repository="owner/repo",
        permissions={"actions": "write", "metadata": "read"},
    )
    binding = SimpleNamespace(repo="owner/repo", org_id="org", installation_id=123, provider_repository_id=789)
    execution = {
        "source_revision": {"S": "a" * 40},
        "definition_revision": {"S": "b" * 40},
        "invocation_id": {"S": "run-1"},
        "default_branch": {"S": "main"},
    }
    calls = []

    async def authority(*_args, **kwargs):
        calls.append(kwargs)
        return issued, binding, execution

    async def token(**_kwargs):
        return "test-token"

    class Provider:
        requests = []
        workflow = (
            b"on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n      adp_source_revision: {}\n      adp_definition_revision: {}\n"
        )
        run = {}
        definition_overrides = {}
        head = "b" * 40
        history = ["b" * 40]
        workflow_at_head = None

        async def request(self, _binding, method, path, **kwargs):
            self.requests.append((method, path, kwargs))
            if "/git/ref/heads/" in path:
                return SimpleNamespace(json=lambda: {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.head}})
            if path == "/graphql":
                return SimpleNamespace(
                    json=lambda: {
                        "data": {
                            "repository": {
                                "object": {"history": {"nodes": [{"oid": oid} for oid in self.history], "pageInfo": {"hasNextPage": False}}}
                            }
                        }
                    }
                )
            if "/contents/" in path:
                content = self.workflow_at_head if self.workflow_at_head is not None and kwargs["params"]["ref"] == self.head else self.workflow
                return SimpleNamespace(
                    json=lambda: {
                        "type": "file",
                        "encoding": "base64",
                        "size": len(content),
                        "content": request.param(content).decode(),
                        **self.definition_overrides,
                    }
                )
            if method == "GET":
                return SimpleNamespace(json=lambda: self.run)
            return SimpleNamespace(status_code=204)

    Provider.issued = issued
    Provider.execution = execution
    monkeypatch.setattr(actions_routes, "_authority", authority)
    monkeypatch.setattr(actions_routes, "installation_token", token)
    monkeypatch.setattr(actions_routes, "WorkflowProvider", Provider)
    return Provider, calls


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("rerun", [False, True])
async def test_unmerged_repair_refuses_dispatch_and_rerun_before_provider_mutation(broker, monkeypatch, late, rerun):
    provider, calls = broker
    provider.run = {
        "path": ".github/workflows/deploy.yml",
        "repository": {"id": 789},
        "event": "push",
        "head_sha": "b" * 40,
        "head_branch": "main",
        "conclusion": "failure",
    }
    original = actions_routes._authority

    async def authority(*args, **kwargs):
        if len(calls) == int(late):
            raise actions_routes.OperationRefusedError("operations_repair_merge_required")
        return await original(*args, **kwargs)

    monkeypatch.setattr(actions_routes, "_authority", authority)
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow=None if rerun else "deploy.yml", run_id=7 if rerun else None, inputs={})
    assert error.value.status_code == 409
    assert error.value.detail == "operations_repair_merge_required"
    assert not any(method == "POST" for method, _, _ in provider.requests)


async def test_dispatch_carries_protected_correlation_and_rechecks_authority(broker):
    provider, calls = broker
    result = await actions_routes._perform(None, None, workflow="deploy.yml", run_id=None, inputs={})
    assert result == {"dispatched": True, "workflow": "deploy.yml", "correlation": "run-1"}
    assert len(calls) == 2 and all(call == {"mutate": True} for call in calls)
    method, path, options = provider.requests[-1]
    assert method == "POST" and path.endswith("/actions/workflows/deploy.yml/dispatches")
    assert options["json"]["ref"] == "main"
    assert options["json"]["inputs"] == {
        "adp_correlation": "run-1",
        "adp_source_revision": "a" * 40,
        "adp_definition_revision": "b" * 40,
    }
    assert all("test-token" == request[2]["token"] for request in provider.requests)


@pytest.mark.parametrize(
    "workflow,selection",
    [
        ("gateway-deploy.yml", "api_product_lifecycle,api_denial_oracle,api_recovery_cleanup"),
        ("gateway-frontend-deploy.yml", "live_browser_create,live_browser_conflict_denial,live_browser_evidence"),
    ],
)
async def test_accepted_product_inventory_dispatches_only_through_reviewed_gateway_workflow(broker, workflow, selection):
    provider, calls = broker
    provider.issued.workflow_allowlist = {workflow}
    provider.issued.product_cases = selection
    provider.workflow = (
        b"on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n"
        b"      adp_source_revision: {}\n      adp_definition_revision: {}\n"
        b"      environment:\n        default: dev\n      product_cases:\n        default: none\n"
    )
    result = await actions_routes._perform(None, None, workflow=workflow, run_id=None, inputs={})
    assert result["dispatched"] is True
    assert len(calls) == 2
    assert provider.requests[-1][2]["json"]["inputs"] == {
        "adp_correlation": "run-1",
        "adp_source_revision": "a" * 40,
        "adp_definition_revision": "b" * 40,
        "product_cases": provider.issued.product_cases,
    }


@pytest.mark.parametrize(
    "workflow,selection",
    [
        ("gateway-deploy.yml", "live_browser_create,live_browser_conflict_denial,live_browser_evidence"),
        ("gateway-frontend-deploy.yml", "api_product_lifecycle,api_denial_oracle,api_recovery_cleanup"),
        ("gateway-frontend-deploy.yml", "live_browser_create"),
    ],
)
async def test_product_selection_cannot_cross_workflows_or_select_partial_inventory(broker, workflow, selection):
    provider, _calls = broker
    provider.workflow = maintained_gateway_workflow(workflow)
    provider.issued.workflow_allowlist = {workflow}
    provider.issued.product_cases = selection
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow=workflow, run_id=None, inputs={})
    assert error.value.status_code == 404
    assert not any(method == "POST" for method, _path, _options in provider.requests)


@pytest.mark.parametrize("environment,selection", [("staging", "none"), ("dev", "api_product_lifecycle"), ("dev", "api_denial_oracle")])
async def test_accepted_product_inventory_refuses_wrong_workflow_defaults(broker, environment, selection):
    provider, _calls = broker
    provider.issued.workflow_allowlist = {"gateway-deploy.yml"}
    provider.issued.product_cases = "api_product_lifecycle,api_denial_oracle,api_recovery_cleanup"
    provider.workflow = (
        b"on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n"
        b"      adp_source_revision: {}\n      adp_definition_revision: {}\n"
        + f"      environment:\n        default: {environment}\n      product_cases:\n        default: {selection}\n".encode()
    )
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow="gateway-deploy.yml", run_id=None, inputs={})
    assert error.value.status_code == 404
    assert not any(method == "POST" for method, _path, _options in provider.requests)


def test_correlated_product_inventory_requires_exact_selected_input():
    defaults = {"environment": "dev", "product_cases": "none"}
    selected = "api_product_lifecycle,api_denial_oracle,api_recovery_cleanup"
    assert actions_routes._inputs_match_defaults({"environment": "dev", "product_cases": selected}, defaults, product_cases=selected)
    for recorded in (
        {"environment": "dev"},
        {"environment": "dev", "product_cases": "none"},
        {"environment": "staging", "product_cases": selected},
        {"environment": "dev", "product_cases": selected, "manual_source_revision": "a" * 40},
    ):
        assert not actions_routes._inputs_match_defaults(recorded, defaults, product_cases=selected)
    assert not actions_routes._inputs_match_defaults({"product_cases": selected}, {"product_cases": selected}, product_cases=selected)


async def test_dispatch_rejects_approval_input_even_when_its_value_is_blank(broker):
    provider, _calls = broker
    provider.workflow += b"      adp_approved_revision:\n        default: ''\n"
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow="deploy.yml", run_id=None, inputs={})
    assert error.value.status_code == 403
    assert error.value.detail == "human_approval_input"
    assert not any(method == "POST" for method, _path, _options in provider.requests)


def maintained_gateway_workflow(workflow="gateway-deploy.yml"):
    return (Path(__file__).resolve().parents[4] / ".github/workflows" / workflow).read_bytes()


@pytest.mark.parametrize("workflow", ["gateway-deploy.yml", "gateway-frontend-deploy.yml"])
async def test_later_identical_definition_dispatch_passes_real_guard_and_branch_race_fails(broker, workflow):
    provider, calls = broker
    provider.workflow = maintained_gateway_workflow(workflow)
    provider.issued.workflow_allowlist = {workflow}
    provider.head = "c" * 40
    provider.history = [provider.head, "b" * 40]
    provider.execution["invocation_id"]["S"] = "orch:11111111-2222-3333-4444-555555555555"
    await actions_routes._perform(None, None, workflow=workflow, run_id=None, inputs={})

    payload = provider.requests[-1][2]["json"]
    assert payload["ref"] == "main"
    assert payload["inputs"]["adp_source_revision"] == provider.execution["source_revision"]["S"] == "a" * 40
    assert payload["inputs"]["adp_definition_revision"] == provider.head
    assert provider.execution["definition_revision"]["S"] == "b" * 40
    assert len(calls) == 2
    assert [options["params"]["ref"] for _, path, options in provider.requests if "/contents/" in path] == ["b" * 40, provider.head]

    document = yaml.safe_load(provider.workflow)
    guards = [
        step["run"] for job in document["jobs"].values() for step in job.get("steps", []) if step.get("name") == "Guard engine delivery revisions"
    ]
    assert guards
    env = {
        **os.environ,
        "ADP_MANUAL_SOURCE": "",
        "ADP_CORRELATION": payload["inputs"]["adp_correlation"],
        "ADP_SOURCE": payload["inputs"]["adp_source_revision"],
        "ADP_DEFINITION": payload["inputs"]["adp_definition_revision"],
        "INPUT_PRODUCT_CASES": "none",
        "INPUT_ENVIRONMENT": "dev",
    }
    for guard in guards:
        for actual, expected in [(provider.head, 0), ("d" * 40, 1)]:
            result = subprocess.run(["bash", "-c", guard], env={**env, "ACTUAL_DEFINITION": actual}, capture_output=True)
            assert result.returncode == expected, result.stderr


@pytest.mark.parametrize("reason", ["unrelated", "changed", "invalid_head"])
async def test_dispatch_refuses_unverified_branch_before_mutation(broker, reason):
    provider, _calls = broker
    provider.head = "c" * 40
    provider.history = [provider.head, "b" * 40]
    if reason == "unrelated":
        provider.history = [provider.head]
    elif reason == "changed":
        provider.workflow_at_head = provider.workflow + b"# changed workflow\n"
    else:
        provider.head = "invalid"
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow="deploy.yml", run_id=None, inputs={})
    assert error.value.status_code == 404
    assert not any(method == "POST" and path != "/graphql" for method, path, _options in provider.requests)


@pytest.mark.parametrize("workflow", ["gateway-deploy.yml", "gateway-frontend-deploy.yml"])
async def test_maintained_gateway_dev_dispatch_does_not_require_non_dev_approval(broker, workflow):
    provider, calls = broker
    provider.workflow = maintained_gateway_workflow(workflow)
    provider.issued.workflow_allowlist = {workflow}
    product_inputs = {}
    provider.issued.product_cases = (
        "api_product_lifecycle,api_denial_oracle,api_recovery_cleanup"
        if workflow == "gateway-deploy.yml"
        else "live_browser_create,live_browser_conflict_denial,live_browser_evidence"
    )
    product_inputs = {"product_cases": provider.issued.product_cases}

    result = await actions_routes._perform(None, None, workflow=workflow, run_id=None, inputs={})

    assert result == {"dispatched": True, "workflow": workflow, "correlation": "run-1"}
    assert len(calls) == 2
    assert provider.requests[-1][2]["json"] == {
        "ref": "main",
        "inputs": {
            "adp_correlation": "run-1",
            "adp_source_revision": "a" * 40,
            "adp_definition_revision": "b" * 40,
            **product_inputs,
        },
    }


async def test_native_product_dispatch_selects_recovery_and_matching_run_adoption(broker):
    provider, _calls = broker
    provider.workflow = maintained_gateway_workflow()
    provider.issued.workflow_allowlist = {"gateway-deploy.yml"}
    provider.issued.product_cases = "api_product_lifecycle,api_denial_oracle,api_recovery_cleanup"
    await actions_routes._perform(None, None, workflow="gateway-deploy.yml", run_id=None, inputs={})
    workflow = yaml.safe_load(provider.workflow)
    specs = workflow[True]["workflow_dispatch"]["inputs"]
    defaults = {name: str(spec.get("default", "")) for name, spec in specs.items()}
    recorded = {**defaults, **provider.requests[-1][2]["json"]["inputs"]}
    assert actions_routes._inputs_match_defaults(recorded, defaults, product_cases=provider.issued.product_cases)
    expression = workflow["jobs"]["product-recovery"]["if"]
    for selection, environment, ref, acceptance, eligible in (
        (recorded["product_cases"], recorded["environment"], "refs/heads/main", "success", True),
        ("none", "dev", "refs/heads/main", "success", False),
        ("api_product_lifecycle", "dev", "refs/heads/main", "success", False),
        (recorded["product_cases"], "prod", "refs/heads/main", "success", False),
        (recorded["product_cases"], "dev", "refs/heads/other", "success", False),
        (recorded["product_cases"], "dev", "refs/heads/main", "failure", False),
    ):
        condition = expression
        for reference, value in {
            "always()": True,
            "github.ref": ref,
            "inputs.environment": environment,
            "inputs.product_cases": selection,
            "needs.product-acceptance.result": acceptance,
            "needs.product-acceptance-guard.result": "success",
            "needs.product-cli-evidence.result": "success",
        }.items():
            condition = condition.replace(reference, repr(value))
        assert bool(eval(condition.replace("&&", "and").replace("||", "or"), {"__builtins__": {}})) is eligible
    for change in ({"product_recovery_hold": "true"}, {"environment": "prod"}, {"product_cases": "none"}):
        assert not actions_routes._inputs_match_defaults({**recorded, **change}, defaults, product_cases=provider.issued.product_cases)
    with pytest.raises(HTTPException):
        await actions_routes._perform(None, None, workflow="gateway-deploy.yml", run_id=None, inputs={"product_recovery_hold": "true"})


@pytest.mark.parametrize(
    "field,value",
    [
        ("environment", {"default": "staging"}),
        ("environment", {"default": "prod"}),
        ("environment", {}),
        ("environment", "dev"),
        ("adp_approved_revision", {"default": "a" * 40}),
        ("adp_approved_revision", {"default": "", "required": True}),
        ("adp_approved_revision", {}),
        ("adp_approved_revision", None),
    ],
)
@pytest.mark.parametrize("workflow", ["gateway-deploy.yml", "gateway-frontend-deploy.yml"])
async def test_gateway_approval_exception_requires_optional_blank_approval_and_dev_default(broker, field, value, workflow):
    provider, _calls = broker
    document = yaml.safe_load(maintained_gateway_workflow(workflow))
    document[True]["workflow_dispatch"]["inputs"][field] = value
    provider.workflow = yaml.safe_dump(document).encode()
    provider.issued.workflow_allowlist = {workflow}

    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow=workflow, run_id=None, inputs={})

    assert error.value.status_code == 403
    assert error.value.detail == "human_approval_input"
    assert not any(method == "POST" for method, _path, _options in provider.requests)


async def test_gateway_approval_exception_does_not_apply_to_other_workflows(broker):
    provider, _calls = broker
    provider.workflow = maintained_gateway_workflow()
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow="deploy.yml", run_id=None, inputs={})
    assert error.value.status_code == 403
    assert not any(method == "POST" for method, _path, _options in provider.requests)


@pytest.mark.parametrize("inputs", [{"environment": "prod"}, {"adp_approved_revision": "a" * 40}])
@pytest.mark.parametrize("workflow", ["gateway-deploy.yml", "gateway-frontend-deploy.yml"])
async def test_gateway_dev_dispatch_still_refuses_custom_inputs(broker, inputs, workflow):
    provider, _calls = broker
    provider.workflow = maintained_gateway_workflow(workflow)
    provider.issued.workflow_allowlist = {workflow}
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow=workflow, run_id=None, inputs=inputs)
    assert error.value.status_code == 404
    assert not any(method == "POST" for method, _path, _options in provider.requests)


@pytest.mark.parametrize("workflow", ["gateway-deploy.yml", "gateway-frontend-deploy.yml"])
async def test_gateway_dev_dispatch_still_requires_identical_pinned_definition(broker, workflow):
    provider, _calls = broker
    provider.workflow = maintained_gateway_workflow(workflow)
    provider.issued.workflow_allowlist = {workflow}
    provider.head = "c" * 40
    provider.history = [provider.head, "b" * 40]
    provider.workflow_at_head = provider.workflow + b"\n# A newer workflow needs a new reviewed definition pin.\n"
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow=workflow, run_id=None, inputs={})
    assert error.value.status_code == 404
    assert not any(method == "POST" and path != "/graphql" for method, path, _options in provider.requests)


@pytest.mark.parametrize("workflow", ["gateway-deploy.yml", "gateway-frontend-deploy.yml"])
async def test_gateway_manual_rerun_cannot_claim_dev_defaults_from_correlation_alone(broker, workflow):
    provider, _calls = broker
    provider.workflow = maintained_gateway_workflow(workflow)
    provider.issued.workflow_allowlist = {workflow}
    provider.run = {
        "path": f".github/workflows/{workflow}",
        "repository": {"id": 789},
        "event": "workflow_dispatch",
        "display_title": "ADP deployment run-1",
        "head_sha": "b" * 40,
        "head_branch": "main",
        "conclusion": "failure",
    }
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow=None, run_id=45, inputs={})
    assert error.value.status_code == 403
    assert error.value.detail == "human_approval_input"
    assert not any(method == "POST" for method, _path, _options in provider.requests)


@pytest.mark.parametrize("content", ["a", "%%%%", "YWJj!", "YQ==extra", "YWJj\u00a0", None, 1, [], {}])
async def test_dispatch_refuses_malformed_base64_content(broker, content):
    provider, _calls = broker
    provider.definition_overrides = {"content": content}
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow="deploy.yml", run_id=None, inputs={})
    assert error.value.status_code == 404
    assert error.value.detail == "actions operation is not authorized"
    assert not any(method == "POST" for method, _path, _options in provider.requests)


async def test_dispatch_accepts_ascii_whitespace_in_base64_content(broker):
    provider, _calls = broker
    encoded = base64.b64encode(provider.workflow).decode()
    provider.definition_overrides = {"content": " \t\r\n\v\f".join(encoded)}
    result = await actions_routes._perform(None, None, workflow="deploy.yml", run_id=None, inputs={})
    assert result["dispatched"] is True


@pytest.mark.parametrize("size", [-1, True, 131073])
async def test_dispatch_refuses_invalid_declared_size(broker, size):
    provider, _calls = broker
    provider.definition_overrides = {"size": size}
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow="deploy.yml", run_id=None, inputs={})
    assert error.value.status_code == 404
    assert not any(method == "POST" for method, _path, _options in provider.requests)


async def test_dispatch_refuses_decoded_size_mismatch(broker):
    provider, _calls = broker
    provider.definition_overrides = {"size": len(provider.workflow) - 1}
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow="deploy.yml", run_id=None, inputs={})
    assert error.value.status_code == 404
    assert not any(method == "POST" for method, _path, _options in provider.requests)


@pytest.mark.parametrize("size", [131072, 131073])
async def test_dispatch_enforces_decoded_size_limit(broker, size):
    provider, _calls = broker
    provider.workflow += b"#" + b"x" * (size - len(provider.workflow) - 1)
    if size == 131072:
        result = await actions_routes._perform(None, None, workflow="deploy.yml", run_id=None, inputs={})
        assert result["dispatched"] is True
    else:
        with pytest.raises(HTTPException) as error:
            await actions_routes._perform(None, None, workflow="deploy.yml", run_id=None, inputs={})
        assert error.value.status_code == 404
        assert not any(method == "POST" for method, _path, _options in provider.requests)


@pytest.mark.parametrize("workflow", [b"on: [", b"\xff", b"on:\n  workflow_dispatch:\n    inputs: null\n"])
async def test_dispatch_refuses_malformed_workflow_document(broker, workflow):
    provider, _calls = broker
    provider.workflow = workflow
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow="deploy.yml", run_id=None, inputs={})
    assert error.value.status_code == 404
    assert not any(method == "POST" for method, _path, _options in provider.requests)


async def test_dispatch_refuses_unlisted_workflow(broker):
    provider, _calls = broker
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow="unsafe.yml", run_id=None, inputs={})
    assert error.value.status_code == 404
    assert provider.requests == []


async def test_rerun_requires_failed_correlated_run(broker):
    provider, _calls = broker
    provider.run = {
        "path": ".github/workflows/deploy.yml",
        "repository": {"id": 789},
        "event": "workflow_dispatch",
        "display_title": "ADP deployment other-run",
        "head_sha": "b" * 40,
        "head_branch": "main",
        "conclusion": "failure",
    }
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow=None, run_id=12, inputs={})
    assert error.value.status_code == 404
    assert not any(method == "POST" for method, _path, _options in provider.requests)
    provider.run["display_title"] = "ADP deployment run-1"
    result = await actions_routes._perform(None, None, workflow=None, run_id=12, inputs={})
    assert result["rerun"] is True
    assert provider.requests[-1][1].endswith("/actions/runs/12/rerun")


async def test_rerun_automatic_deployment_requires_current_revision_and_branch(broker):
    provider, _calls = broker
    provider.run = {
        "path": ".github/workflows/deploy.yml",
        "repository": {"id": 789},
        "event": "push",
        "head_sha": "b" * 40,
        "head_branch": "main",
        "conclusion": "failure",
    }
    provider.workflow = b"on: [push]\n"
    assert (await actions_routes._perform(None, None, workflow=None, run_id=12, inputs={}))["rerun"]
    provider.requests.clear()
    for name, value in [("head_sha", "c" * 40), ("head_branch", "other"), ("event", "pull_request")]:
        previous = provider.run[name]
        provider.run[name] = value
        with pytest.raises(HTTPException):
            await actions_routes._perform(None, None, workflow=None, run_id=12, inputs={})
        assert not any(method == "POST" for method, _, _ in provider.requests)
        provider.run[name] = previous


async def test_rerun_of_the_workers_own_dispatch_is_allowed_at_a_later_head(broker):
    """#7828: engine dispatches run at the default-branch tip, which is past the pinned
    definition as soon as main moves (door3: run head e76eea36, pin bcf48fa7). The
    correlation title proves the run is this execution's own dispatch; the workflow is
    then verified byte-identical at the run's own head."""
    provider, _calls = broker
    provider.run = {
        "path": ".github/workflows/deploy.yml",
        "repository": {"id": 789},
        "event": "workflow_dispatch",
        "display_title": "ADP deployment run-1",
        "head_sha": "c" * 40,
        "head_branch": "main",
        "conclusion": "failure",
    }
    result = await actions_routes._perform(None, None, workflow=None, run_id=12, inputs={})
    assert result["rerun"] is True
    refs = [options.get("params", {}).get("ref") for _method, path, options in provider.requests if "/contents/" in path]
    assert refs == ["b" * 40, "c" * 40]  # pin, then the run's own head — never the moving branch tip
    assert provider.requests[-1][1].endswith("/actions/runs/12/rerun")

    provider.requests.clear()
    provider.run["display_title"] = "ADP deployment someone-else"
    with pytest.raises(HTTPException):
        await actions_routes._perform(None, None, workflow=None, run_id=12, inputs={})
    assert not any(method == "POST" for method, _path, _options in provider.requests)


async def test_rerun_refuses_a_push_run_at_another_head_even_when_titled(broker):
    provider, _calls = broker
    provider.run = {
        "path": ".github/workflows/deploy.yml",
        "repository": {"id": 789},
        "event": "push",
        "display_title": "ADP deployment run-1",
        "head_sha": "c" * 40,
        "head_branch": "main",
        "conclusion": "failure",
    }
    provider.workflow = b"on: [push]\n"
    with pytest.raises(HTTPException):
        await actions_routes._perform(None, None, workflow=None, run_id=12, inputs={})
    assert not any(method == "POST" for method, _path, _options in provider.requests)


async def test_logs_can_be_narrowed_to_the_end_of_the_tail(broker, monkeypatch):
    provider, _calls = broker
    provider.run = {
        "id": 12,
        "repository": {"id": 789},
        "path": ".github/workflows/deploy.yml",
        "event": "workflow_dispatch",
        "display_title": "ADP deployment run-1",
        "status": "completed",
        "conclusion": "failure",
        "head_sha": "c" * 40,
        "head_branch": "main",
        "run_attempt": 1,
        "html_url": "https://github.com/org/repo/actions/runs/12",
        "created_at": "2026-10-15T17:18:57Z",
        "updated_at": "2026-10-15T17:23:09Z",
    }
    full = "setup " * 400 + "##[error]Failed to CreateArtifact: quota"
    monkeypatch.setattr(actions_routes, "fetch_log_tail", AsyncMock(return_value=(full, False)))
    narrowed = await actions_routes._observe(None, None, run_id=12, logs=True, tail_bytes=512)
    assert actions_routes.fetch_log_tail.await_args.kwargs["failure_focus"] is False
    assert narrowed["truncated"] is True and len(narrowed["log_tail"].encode()) == 512
    assert narrowed["log_tail"].endswith("##[error]Failed to CreateArtifact: quota")
    whole = await actions_routes._observe(None, None, run_id=12, logs=True)
    assert actions_routes.fetch_log_tail.await_args.kwargs["failure_focus"] is True
    assert whole["log_tail"] == full and whole["truncated"] is False


def test_runtime_hold_reasons_name_cluster_read_refusals():
    """The worker must see a refused cluster read-back by name, not as "unavailable" (#7870)."""
    from src.agentauth.actions_routes import RUNTIME_HOLD_REASONS

    assert {
        "deployment_runtime_read_forbidden",
        "deployment_runtime_read_failed",
        "deployment_door_identity_probe_unreachable",
        "deployment_provider_response_limit",
    } <= RUNTIME_HOLD_REASONS
    assert "deployment_door_identity_probe_failed" not in RUNTIME_HOLD_REASONS  # a Door that does not enforce is a wrong runtime
    assert "deployment_runtime_mismatch" not in RUNTIME_HOLD_REASONS


async def test_manual_rerun_rejects_approval_input_even_for_own_failed_run(broker):
    provider, _calls = broker
    provider.workflow += b"      adp_approved_revision:\n        default: ''\n"
    provider.run = {
        "path": ".github/workflows/deploy.yml",
        "repository": {"id": 789},
        "event": "workflow_dispatch",
        "display_title": "ADP deployment run-1",
        "head_sha": "b" * 40,
        "head_branch": "main",
        "conclusion": "failure",
    }
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow=None, run_id=12, inputs={})
    assert error.value.status_code == 403
    assert error.value.detail == "human_approval_input"
    assert not any(method == "POST" for method, _path, _options in provider.requests)


def proof_workflow():
    return (
        b"on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n"
        b"      adp_source_revision: {}\n      adp_definition_revision: {}\n"
        b"      environment:\n        default: dev\n      product_cases:\n        default: none\n"
        b"      proof_phase:\n        default: none\n"
    )


async def test_identity_proof_phase_dispatch_binds_revisions_and_selection(broker):
    provider, calls = broker
    provider.workflow = proof_workflow()
    provider.issued.workflow_allowlist = {"gateway-deploy.yml"}
    provider.issued.proof_phase = "stage.identity-proof"
    result = await actions_routes._perform(None, None, workflow="gateway-deploy.yml", run_id=None, inputs={})
    assert result == {"dispatched": True, "workflow": "gateway-deploy.yml", "correlation": "run-1"}
    assert len(calls) == 2
    assert provider.requests[-1][2]["json"]["inputs"] == {
        "adp_correlation": "run-1",
        "adp_source_revision": "a" * 40,
        "adp_definition_revision": "b" * 40,
        "proof_phase": "stage.identity-proof",
    }


async def test_existing_gateway_deploy_without_accepted_proof_never_selects_proof(broker):
    provider, _calls = broker
    provider.workflow = proof_workflow()
    provider.issued.workflow_allowlist = {"gateway-deploy.yml"}
    await actions_routes._perform(None, None, workflow="gateway-deploy.yml", run_id=None, inputs={})
    assert "proof_phase" not in provider.requests[-1][2]["json"]["inputs"]


@pytest.mark.parametrize(
    "phase,workflow,custom",
    [
        ("stage.identity-proof", "gateway-deploy.yml", {"gateway_revision": "f" * 40}),
        ("stage.identity-proof", "tools-live-evaluation.yml", {}),
        ("unreviewed", "gateway-deploy.yml", {}),
    ],
)
async def test_proof_selection_rejects_caller_inputs_and_wrong_reviewed_workflow(broker, phase, workflow, custom):
    provider, _calls = broker
    provider.workflow = proof_workflow()
    provider.issued.workflow_allowlist = {workflow}
    provider.issued.proof_phase = phase
    with pytest.raises(HTTPException) as error:
        await actions_routes._perform(None, None, workflow=workflow, run_id=None, inputs=custom)
    assert error.value.status_code == 404
    assert not any(method == "POST" for method, _path, _options in provider.requests)


@pytest.mark.parametrize(
    "definition",
    [
        proof_workflow().replace(b"default: none\n", b"default: stage.identity-proof\n"),
        proof_workflow().replace(b"default: dev", b"default: staging"),
        proof_workflow().replace(b"      proof_phase:\n        default: none\n", b""),
    ],
)
async def test_proof_selection_rejects_changed_definition_defaults(broker, definition):
    provider, _calls = broker
    provider.workflow = definition
    provider.issued.workflow_allowlist = {"gateway-deploy.yml"}
    provider.issued.proof_phase = "stage.identity-proof"
    with pytest.raises(HTTPException):
        await actions_routes._perform(None, None, workflow="gateway-deploy.yml", run_id=None, inputs={})
    assert not any(method == "POST" for method, _path, _options in provider.requests)


def test_proof_context_requires_exact_server_bound_phase_and_source_revision():
    defaults = {"environment": "dev", "product_cases": "none", "proof_phase": "none"}
    recorded = {"environment": "dev", "product_cases": "none", "proof_phase": "stage.identity-proof"}

    def matches(inputs, definitions=defaults):
        return actions_routes._inputs_match_defaults(inputs, definitions, proof_phase="stage.identity-proof", source_revision="a" * 40)

    assert matches(recorded)
    for changes in (
        {"proof_phase": "none"},
        {"environment": "staging"},
        {"product_cases": "api_product_lifecycle,api_denial_oracle,api_recovery_cleanup"},
        {"manual_source_revision": "a" * 40},
    ):
        assert not matches({**recorded, **changes})
    assert matches({"proof_phase": "stage.identity-proof"})
    assert not matches({"environment": "dev"})
    assert not matches(recorded, {**defaults, "proof_phase": "stage.identity-proof"})
    assert not actions_routes._inputs_match_defaults(recorded, defaults, proof_phase="stage.identity-proof", source_revision="unbound")
