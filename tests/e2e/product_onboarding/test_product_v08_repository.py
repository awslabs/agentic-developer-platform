"""Failure and recovery checks for the owned repository lifecycle, offline only."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_v08_repository import RepositoryRecovery, fingerprint


@pytest.fixture
def owned():
    fixture = {"run_id": "product-123-1", "tenant_id": "tenant", "actor_id": "actor", "product_id": "product",
               "project_id": "project", "owner": {"access_token": "offline-token"}}
    template = {"id": 91, "name": "template", "is_template": True, "owner": {"id": 42, "login": "example"}}
    reference = {"tenant_id": "tenant", "project_id": "project", "source_connection_id": "connection", "record_id": "91"}
    protections = {"required_status_checks": {"strict": True, "contexts": []}, "enforce_admins": True,
                   "required_pull_request_reviews": {"required_approving_review_count": 1, "dismiss_stale_reviews": True,
                                                     "require_code_owner_reviews": False}, "restrictions": None}
    branch_protection = {**deepcopy(protections), "enforce_admins": {"enabled": True}}
    plan = {"name": "eval-product-product-123-1-repository", "confirmed": False, "visibility": "private",
            "owner_native_id": "42", "connection_ref": {"kind": "github_installation", "id": "connection"},
            "template_ref": {**reference, "record_type": "repository", "record_revision": "a" * 40},
            "protections_ref": {**reference, "record_type": "repository_protections", "record_revision": fingerprint(protections)}}
    installation = {"id": 17, "account": {"id": 42}, "repository_selection": "all",
                    "permissions": {"administration": "write", "contents": "write"}}
    state = SimpleNamespace(document={"cases": {"repository": {"manifest": {key: fixture[key] for key in
                            ("run_id", "actor_id", "product_id", "project_id")}}}})
    saves, calls, api_calls, artifacts = [], [], [], []

    def save(value):
        saves.append(deepcopy(value))
        state.document = deepcopy(value)

    state.save = save
    observed = {"repository": None, "delete_status": 204, "delete_timeout": False, "installation_status": 200}
    operation = {"id": "operation", "kind": "startHandoff", "tenant_id": "tenant", "product_id": "product",
                 "project_id": "project", "state": "succeeded", "repository": {"native_id": "92", "owner_native_id": "42",
                 "applied_plan": {**plan, "confirmed": True}, "coverage": "complete", "protections_applied": True}}
    preview = {"id": "preview", "kind": "repositoryPreview", "tenant_id": "tenant", "product_id": "product",
               "project_id": "project", "revision": 1, "repository_plan": deepcopy(plan), "handoff_operation_id": "operation"}

    def get(url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer offline-token"
        api_calls.append(("GET", url))
        data = preview if url.endswith("/preview") else operation
        return SimpleNamespace(status=200, json=lambda: deepcopy(data), headers={})

    def post(url, **kwargs):
        assert url.endswith("/operation/reconcile")
        api_calls.append(("POST", url))
        operation["state"] = "succeeded"
        return SimpleNamespace(status=200, json=lambda: deepcopy(operation), headers={})

    def github(method, path):
        calls.append((method, path))
        if method == "DELETE":
            journal = state.document["cases"]["repository"]["repository_recovery"]
            assert journal["delete_requested"] and journal["native_id"] == "92"
            if observed["delete_status"] == 204:
                observed["repository"] = None
            if observed["delete_timeout"]:
                observed["delete_timeout"] = False
                raise TimeoutError("response lost after delete")
            return observed["delete_status"], None
        assert method == "GET"
        if path == "/app/installations/17":
            return observed["installation_status"], deepcopy(installation)
        if path == "/repositories/91":
            return 200, deepcopy(template)
        if path.endswith("/branches/main/protection"):
            return 200, deepcopy(branch_protection)
        if path == "/repositories/92" or path == "/repos/example/" + plan["name"]:
            return (200, deepcopy(observed["repository"])) if observed["repository"] else (404, {})
        raise AssertionError("Unexpected provider request: " + path)

    def artifact(name, value):
        artifacts.append(deepcopy(value))
        return "private:" + name

    provider = SimpleNamespace(state=state, base_url="https://example.invalid", request=SimpleNamespace(get=get, post=post))
    recovery = RepositoryRecovery(provider, "repository", fixture, github, artifact)
    session = {"id": "session", "tenant_id": "tenant", "revision": 1, "state": "open"}
    prepared = dict(session=session, plan=plan, owner_login="example", installation_id="17",
                    template_snapshot=template, expected_protections=protections)
    recovery.prepare(**prepared)

    def confirm(*, lost=True):
        recovery.record("preview", {"preview": deepcopy(preview), "key": "preview_key_123456"})
        recovery.record("confirmation_requested", {"request": {"target": "repository_create", "action": "create_repository",
                         "preview_id": "preview", "repository_plan": {**plan, "confirmed": True}}, "key": "confirm_key_123456"})
        observed["repository"] = {"id": 92, "name": plan["name"], "owner": {"id": 42, "login": "example"},
                                  "visibility": "private", "default_branch": "main", "description": "ADP repository creation: operation"}
        if not lost:
            recovery.record("confirmation_observed", deepcopy(operation))

    return SimpleNamespace(recovery=recovery, state=state, saves=saves, calls=calls, api_calls=api_calls,
                           artifacts=artifacts, observed=observed, operation=operation, preview=preview,
                           installation=installation, template=template, confirm=confirm, prepared=prepared, branch_protection=branch_protection)


def test_provider_observer_reports_independent_identity_and_actual_protections(owned):
    assert owned.recovery.observe()["repositories"] == []
    owned.confirm()
    value = owned.recovery.observe()
    assert value["repositories"][0]["native_id"] == "92"
    assert value["repositories"][0]["protections"] == owned.prepared["expected_protections"]
    assert value["observation_ref"] == "private:repository-observation"
    assert all(method == "GET" for method, _ in owned.calls)


def test_provider_observer_rejects_a_real_protection_mismatch(owned):
    owned.confirm()
    owned.branch_protection["required_pull_request_reviews"]["required_approving_review_count"] = 0
    with pytest.raises(ValueError, match="protections differ"):
        owned.recovery.observe()
    assert not owned.artifacts


def test_lost_confirmation_resolves_original_operation_and_deletes_only_owned_repo(owned):
    owned.confirm()
    receipt = owned.recovery.cleanup()
    assert receipt["native_id"] == "92" and receipt["owned_absent"] and receipt["existing_unchanged"]
    assert receipt["receipt_ref"] == "private:repository-cleanup"
    assert [path for method, path in owned.calls if method == "DELETE"] == ["/repos/example/eval-product-product-123-1-repository"]
    assert all(method == "GET" for method, _ in owned.api_calls)
    assert owned.recovery.load()["cleanup_pending"] is False
    assert "offline-token" not in str(owned.saves + owned.artifacts)


def test_unknown_operation_reconciles_existing_effect_before_deletion(owned):
    owned.confirm()
    owned.operation["state"] = "outcome_unknown"
    assert owned.recovery.cleanup()["owned_absent"]
    assert [url for method, url in owned.api_calls if method == "POST"] == [
        "https://example.invalid/api/v1/products/product/projects/project/operations/operation/reconcile"]


def test_recovery_after_lost_delete_response_does_not_issue_another_deletion(owned):
    owned.confirm()
    owned.observed["delete_timeout"] = True
    with pytest.raises(TimeoutError):
        owned.recovery.cleanup()
    assert owned.recovery.load()["cleanup_pending"] is True
    assert owned.recovery.load()["delete_requested"] is True
    assert owned.recovery.cleanup()["owned_absent"]
    assert sum(method == "DELETE" for method, _ in owned.calls) == 1


@pytest.mark.parametrize("fault", ["pending", "unlinked_preview", "wrong_operation", "wrong_plan", "scope", "marker", "native_id", "visibility", "template", "selected", "permission", "access_denied"])
def test_uncertain_or_changed_ownership_never_deletes(owned, fault):
    owned.confirm(lost=False)
    if fault == "pending":
        owned.operation["state"] = "running"
    elif fault == "unlinked_preview":
        owned.preview["handoff_operation_id"] = None
    elif fault == "wrong_operation":
        owned.preview["handoff_operation_id"] = "another-operation"
    elif fault == "wrong_plan":
        owned.operation["repository"]["applied_plan"]["name"] = "another-repository"
    elif fault == "scope":
        owned.operation["product_id"] = "another-product"
    elif fault == "marker":
        owned.observed["repository"]["description"] = "shared repository"
    elif fault == "native_id":
        owned.observed["repository"]["id"] = 93
    elif fault == "visibility":
        owned.observed["repository"]["visibility"] = "public"
    elif fault == "template":
        owned.template["name"] = "changed-template"
    elif fault == "selected":
        owned.installation["repository_selection"] = "selected"
    elif fault == "permission":
        owned.installation["permissions"]["administration"] = "read"
    else:
        owned.observed["installation_status"] = 403
    with pytest.raises((ValueError, RuntimeError)):
        owned.recovery.cleanup()
    assert not any(method == "DELETE" for method, _ in owned.calls)
    assert owned.recovery.load()["cleanup_pending"] is True and not owned.artifacts


def test_delete_refusal_retains_pending_ownership_and_does_not_publish_cleanup(owned):
    owned.confirm()
    owned.observed["delete_status"] = 403
    with pytest.raises(RuntimeError, match="HTTP 403"):
        owned.recovery.cleanup()
    assert owned.recovery.load()["cleanup_pending"] and not owned.artifacts
    assert owned.observed["repository"] is not None


def test_missing_created_repository_without_owned_deletion_is_not_cleanup(owned):
    owned.confirm()
    owned.observed["repository"] = None
    with pytest.raises(RuntimeError, match="absence is unproven"):
        owned.recovery.cleanup()
    assert not any(method == "DELETE" for method, _ in owned.calls) and not owned.artifacts


def test_no_confirmation_can_retire_without_provider_mutation(owned):
    receipt = owned.recovery.cleanup()
    assert receipt["native_id"] is None and receipt["delete_requested"] is False
    assert not owned.api_calls and not any(method == "DELETE" for method, _ in owned.calls)


def test_retired_repository_name_cannot_be_deleted_again(owned):
    owned.confirm()
    before = deepcopy(owned.observed["repository"])
    owned.recovery.cleanup()
    owned.observed["repository"] = {**before, "id": 99}
    with pytest.raises(ValueError, match="differs from the owned receipt"):
        owned.recovery.cleanup()
    assert sum(method == "DELETE" for method, _ in owned.calls) == 1


def test_wrong_manifest_or_second_intent_is_rejected(owned):
    with pytest.raises(ValueError, match="existing repository intent"):
        owned.recovery.prepare(**owned.prepared)
    owned.state.document["cases"]["repository"]["manifest"]["product_id"] = "other"
    with pytest.raises(ValueError, match="durable create receipt"):
        owned.recovery.cleanup()
    assert not any(method == "DELETE" for method, _ in owned.calls)
