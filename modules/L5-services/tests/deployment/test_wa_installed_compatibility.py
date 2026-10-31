"""Real HTTP read protocol with offline runtimes; never installed acceptance."""

from copy import deepcopy
import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import qualification_well_architected_compatibility as compatibility
import qualification_well_architected_acceptance as acceptance
from test_installed_artifact_series import selection as installed_selection
from l5_services.findings import normalize_result
from l5_services.models.run import Run, view_run


@pytest.fixture
def artifact_selection(tmp_path):
    return installed_selection.__wrapped__(tmp_path)


async def serialized_record(item, now):
    """Use the production public projections and durable recovery export."""
    from src.products.l5_security_readback import read_recovery_state

    scope = {**item["scope"], "owner_id": "reader", "relationship_revision": "1", "visibility": "only_me"}
    reference = {"tenant_id": scope["tenant_id"], "project_id": scope["project_id"],
                 "source_connection_id": "connection", "record_type": "connection", "record_id": "connection",
                 "record_revision": "1"}
    space = {**reference, "record_type": "agent_space", "record_id": "space"}
    native = {**reference, "record_type": "native_job", "record_id": "original-native-job"}
    identity = {"account_id": "000000000000", "region": "us-east-1",
                "role_arn": "arn:aws:iam::000000000000:role/example"}
    run = Run(tenant_id=scope["tenant_id"], product_id=scope["product_id"], project_id=scope["project_id"],
              service_id=item["service_id"], run_id=item["run_id"], configuration_id="original-config",
              configuration_revision=2, binding_id="binding", binding_generation=1, trigger_id="manual",
              revision=3, origin="adp_submitted", scope=scope, state="succeeded", provider_state="completed",
              deadline_at=now + timedelta(hours=1), native_job_ref=native, manifest={"sources": []},
              input={"service_id": item["service_id"], "capability": "threat_model" if item["service_id"] == "security" else "release_readiness",
                     "sources": []}, admission={"scope": scope, "connection_ref": reference,
                                                 "provider_identity": identity, "native_space_ref": space})
    result, _ = normalize_result(run, item["result_id"], item["result_revision"],
                                  {"findings": [], "coverage": "complete"}, now)
    recovery = None
    if item["service_id"] == "security":
        binding = SimpleNamespace(generation=1, state="ready", gaps=[], configuration_id=run.configuration_id,
                                   connection_ref=reference, scope=scope, provider_identity=identity, native_resource_ref=space)
        grant = SimpleNamespace(revision=1, binding_generation=1, capabilities=["threat_model"], revoked_at=None,
                                 expires_at=now + timedelta(hours=1))
        attempt = SimpleNamespace(attempt_id="original-attempt", operation="submit", status="completed",
                                   first_work_id="original-work", native_job_ref=native, reconcile_checks=1, started_at=now)
        work = SimpleNamespace(work_id="original-work", kind="run", generation=1, fence=2, attempts=1,
                                completed_at=now, last_enqueued_at=now)
        async def rows(statement):
            entity = statement.column_descriptions[0]["entity"].__name__
            return SimpleNamespace(all=lambda: {"WorkerAttempt": [attempt], "Work": [work], "Publication": []}[entity])
        async def get_grant(*args, **kwargs):
            return grant
        async def authority(*args):
            return None, {"authorization": {"delegation_id": "grant"}, "scope": scope,
                          "connection_ref": reference, "configuration_id": run.configuration_id, "configuration_revision": 2}
        async def get_run(*args):
            return run
        async def get_binding(*args):
            return binding
        async def bindings(*args):
            return SimpleNamespace(binding=get_binding)
        backend = SimpleNamespace(actor=SimpleNamespace(account_type="human", auth_source="jwt", token_use="access",
                                  expires_at=now + timedelta(hours=1), org_id=scope["tenant_id"], user_id="reader"),
                                  db=SimpleNamespace(expire_all=lambda: None, get=get_grant, scalars=rows),
                                  binding_authority=authority, get_run=get_run, binding_store=bindings)
        recovery = await read_recovery_state(backend, scope["product_id"], scope["project_id"], run.run_id)
    return {"run": view_run(run), "result": result.payload, "recovery": recovery}


@pytest.fixture
def observed(artifact_selection, tmp_path, monkeypatch):
    monkeypatch.setenv("BG_TOKEN_SECRET_KEY", "offline-compatibility-test-token-key-not-for-production")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    config, fixture, _ = artifact_selection
    records = [{"service_id": service, "gateway_url": "https://product.example/", "token_env": "OWNER_TOKEN",
                "scope": {"tenant_id": "tenant", "product_id": "product", "project_id": "project"},
                "run_id": service + "-run", "result_id": service + "-result", "result_revision": 1}
               for service in ("security", "devops")]
    selected = {"schema_version": 1, "source_revision": "a" * 40, "environment": "dev",
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(), "records": records, "stages": {}}
    state, calls = {"fault": None, "changed": False}, []
    runtime = {}
    for index, stage in enumerate(compatibility.STAGES):
        values = {**vars(fixture), "source_revision": ("b" if index == 0 else "a") * 40,
                  "database_head": "old-head" if index == 0 else "head-1", "product_id": "product",
                  "probe_id": "probe", "nonce": "f" * 64, "result_sha256": "e" * 64,
                  "deadline_seconds": 30, "max_spend_usd": "1.00", "max_attempts": 1,
                  "owned_resources": ["selected-resource"]}
        path = tmp_path / (stage + "-fixture.json")
        path.write_text(json.dumps({"schema_version": 1, "installed_release": values}))
        path.chmod(0o600)
        selected["stages"][stage] = {"fixture_path": str(path), "fixture_sha256": sha256(path.read_bytes()).hexdigest(),
                                     "runtime": config}
        runtime[stage] = {"source": "protected-installed-gateway-read", "account_id": fixture.account_id,
                         "region": "us-east-1", "role_arn": fixture.role_arn, "source_revision": values["source_revision"],
                         "schema_sha256": fixture.schema_sha256, "wheel_sha256": fixture.wheel_sha256,
                         "gateway_image_digest": fixture.gateway_image_digest, "proofs_sha256": "f" * 64,
                         "gateway": {"pod_uids": ["pod-" + str(index)], "migration_head": values["database_head"],
                                     "deployment_uid": "deployment", "deployment_generation": index + 1}}

    wire = {item["service_id"]: asyncio.run(serialized_record(item, datetime.now(UTC))) for item in records}

    def connection(item):
        def respond(request):
            assert request.method == "GET"
            calls.append(request.url.path)
            path = request.url.path
            if path == "/api/auth/me":
                return httpx.Response(200, json={"user_id": "reader", "org_id": "tenant", "account_type": "human"})
            if state["fault"] == "missing":
                return httpx.Response(404, json={"detail": {"code": "not_found"}})
            if state["fault"] == "redirect":
                return httpx.Response(302, headers={"location": "https://unselected.example/"})
            serialized = deepcopy(wire[item["service_id"]])
            run, result, recovery = (serialized[name] for name in ("run", "result", "recovery"))
            if state["changed"]:
                result["coverage"] = "partial"
            if state["fault"] == "foreign":
                result["scope"] = {**item["scope"], "project_id": "foreign"}
            if state["fault"] == "result-revision":
                result["revision"] = 2
            if path.endswith("/recovery-state"):
                assert item["service_id"] == "security"
                if state["fault"] == "empty-recovery":
                    recovery["attempts"] = []
                return httpx.Response(200, json=recovery)
            if "/results/" in path:
                return httpx.Response(200, json=result)
            if "/runs/" in path:
                return httpx.Response(200, json=run)
            pytest.fail("unexpected route: " + path)
        return httpx.Client(base_url=item["gateway_url"], transport=httpx.MockTransport(respond), follow_redirects=False)

    def read_runtime(value, stage):
        assert value == selected
        return deepcopy(runtime[stage])

    series = compatibility.CompatibilitySeries(tmp_path / "compatibility-checkpoints", selected, read_runtime=read_runtime,
                read_records=lambda value: compatibility.records_read(value, connection))
    return series, selected, runtime, state, calls


def checkpoints(series):
    for stage in compatibility.STAGES:
        series.checkpoint(stage)


def test_collects_exact_old_records_and_recovery_without_claiming_rollback_or_acceptance(observed):
    series, selected, _, _, calls = observed
    checkpoints(series)
    report = series.verify()
    assert report["old_records_retained"] is True and report["gateway_pods_replaced"] is True
    assert report["source_revision"] == selected["source_revision"]
    assert report["migration_heads"] == ["old-head", "head-1", "head-1"]
    assert report["board_tasks"] == ["AC-01-t2", "SCN-01-t1"]
    assert report["outcome"] == "incomplete" and report["native_qualified"] is False
    assert "rollback_operation_not_observed" in report["limitations"]
    assert "product_origin_not_bound_to_gateway_probe" in report["limitations"]
    assert len(set(report["checkpoint_sha256"])) == 3
    rows = series.read("before-transition")["snapshot"]["records"]
    assert rows[0]["run"]["revision"] == 3 and rows[0]["result"]["revision"] == 1
    assert rows[0]["run"]["admission"]["configuration_revision"] == 2
    assert rows[0]["result"]["scope"]["owner_id"] == "reader"
    assert rows[0]["recovery"]["work"][0]["fence"] == 2
    assert any("/services/security/" in path and path.endswith("/recovery-state") for path in calls)
    assert not any("/services/devops/" in path and path.endswith("/recovery-state") for path in calls)


@pytest.mark.parametrize("fault", ["missing", "redirect", "foreign", "result-revision", "empty-recovery"])
def test_missing_or_unselected_product_evidence_is_rejected(observed, fault):
    series, _, _, state, _ = observed
    state["fault"] = fault
    with pytest.raises((ValueError, httpx.HTTPStatusError)):
        series.checkpoint("before-transition")
    assert series.journal.read("before-transition.json") is None


def test_after_cannot_invent_missing_historical_baseline(observed):
    with pytest.raises(ValueError, match="missing original"):
        observed[0].checkpoint("after-transition")


def test_existing_checkpoint_is_never_overwritten_with_new_evidence(observed):
    series, _, _, state, _ = observed
    first = series.checkpoint("before-transition")
    state["changed"] = True
    assert series.checkpoint("before-transition") == first


def test_changed_retained_result_during_transition_cannot_be_called_compatible(observed):
    series, _, _, state, _ = observed
    series.checkpoint("before-transition")
    state["changed"] = True
    series.checkpoint("after-transition")
    series.checkpoint("after-recovery")
    with pytest.raises(ValueError, match="old public records"):
        series.verify()


def test_current_record_drift_invalidates_previously_matching_checkpoints(observed):
    series, _, _, state, _ = observed
    checkpoints(series)
    state["changed"] = True
    with pytest.raises(ValueError, match="changed after"):
        series.verify()


@pytest.mark.parametrize("fault", ["source", "schema", "empty-pods", "target", "same-pods"])
def test_installed_identity_and_recovery_replacement_are_observed_not_assumed(observed, fault):
    series, _, runtime, _, _ = observed
    if fault == "source":
        runtime["before-transition"]["source_revision"] = "a" * 40
    elif fault == "schema":
        runtime["after-transition"]["gateway"]["migration_head"] = "different-head"
    elif fault == "empty-pods":
        runtime["after-transition"]["gateway"]["pod_uids"] = []
    elif fault == "target":
        runtime["after-transition"]["gateway"]["deployment_uid"] = "another-deployment"
    else:
        runtime["after-recovery"]["gateway"]["pod_uids"] = runtime["after-transition"]["gateway"]["pod_uids"]
    if fault == "same-pods":
        checkpoints(series)
        assert series.verify()["gateway_pods_replaced"] is False
    else:
        with pytest.raises(ValueError):
            checkpoints(series)
            series.verify()


def rewrite(series, stage, change):
    path = series.journal.directory / (stage + ".json")
    value = json.loads(path.read_text())
    change(value)
    path.write_text(json.dumps(value))


@pytest.mark.parametrize("fault", ["historical", "broken-chain", "selection", "rehash-wrong-source"])
def test_historical_or_mismatched_checkpoint_rejected_even_with_rehashed_content(observed, fault):
    series = observed[0]
    checkpoints(series)
    def change(value):
        if fault == "historical":
            value["read_started_at"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        elif fault == "broken-chain":
            value["previous_sha256"] = "0" * 64
        elif fault == "selection":
            value["selection_sha256"] = "0" * 64
        else:
            value["snapshot"]["runtime"]["source_revision"] = "f" * 40
            value["snapshot_sha256"] = compatibility.artifacts.canonical(value["snapshot"])
    rewrite(series, "after-transition", change)
    with pytest.raises(ValueError):
        series.verify()


def test_runtime_racing_row_read_does_not_create_checkpoint(observed):
    series, _, runtime, _, _ = observed
    calls = 0
    def changing(selection, stage):
        nonlocal calls
        calls += 1
        value = deepcopy(runtime[stage])
        value["gateway"]["deployment_generation"] = calls
        return value
    series.read_runtime = changing
    with pytest.raises(ValueError, match="changed during"):
        series.checkpoint("before-transition")


def test_partial_compatibility_does_not_promote_original_acceptance(observed):
    series = observed[0]
    checkpoints(series)
    progress = series.verify()
    case = {"run_id": "review", "result_revision": 1, "result": {"scope": {"tenant_id": "tenant"}}}
    observation = {"run_id": "review", "result_revision": 1, "scope": case["result"]["scope"]}
    report = acceptance.evaluate([case, case], [observation, observation],
                                  {"source_revision": "a" * 40, "environment": "dev"}, compatibility=progress)
    assert report["compatibility_progress"] == progress
    assert next(row for row in report["story_criteria"] if row["id"] == "WA07/AC-01")["outcome"] == "incomplete"
    assert next(row for row in report["live_checks"] if row["id"] == "schema-compatible")["outcome"] == "incomplete"
    progress["outcome"] = "passed"
    with pytest.raises(ValueError, match="cannot promote"):
        acceptance.evaluate([case, case], [observation, observation],
                              {"source_revision": "a" * 40, "environment": "dev"}, compatibility=progress)


@pytest.mark.parametrize("fault", [None, "source", "migration", "wheel", "environment"])
def test_release_emitter_rechecks_exact_installed_linkage(observed, monkeypatch, fault):
    series, _, runtime, _, _ = observed
    checkpoints(series)
    context = {"source_revision": "a" * 40, "environment": "dev"}
    current = runtime["after-recovery"]
    installed = {"source": "independent-installed-read", "source_revision": "a" * 40, "migration_head": "head-1",
                 "digests": {"schema": current["schema_sha256"], "wheel": current["wheel_sha256"],
                             "gateway": current["gateway_image_digest"]}}
    if fault == "source":
        installed["source_revision"] = "b" * 40
    elif fault == "migration":
        installed["migration_head"] = "unrelated-head"
    elif fault == "wheel":
        installed["digests"]["wheel"] = "0" * 64
    elif fault == "environment":
        context["environment"] = "prod"
    def factory(path, selected):
        assert path == series.journal.directory and selected == series.selection
        return series
    monkeypatch.setattr(compatibility, "CompatibilitySeries", factory)
    if fault:
        with pytest.raises(ValueError):
            compatibility.read_progress(series.journal.directory.parent, context, installed)
    else:
        assert compatibility.read_progress(series.journal.directory.parent, context, installed)["old_records_retained"] is True
