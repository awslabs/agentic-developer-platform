"""SCN-01: trusted worker executes selected contract producers on one clone."""

import importlib.util
import json
import sys
import uuid
from pathlib import Path
from unittest.mock import Mock

import pytest

INGESTION = Path(__file__).resolve().parents[2] / "images" / "ingestion"
sys.path.insert(0, str(INGESTION))


def script(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_context_fixture", INGESTION / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("scenario", ["search_disabled", "revision_changed", "search_enabled", "legacy_product", "personal"])
def test_frozen_plan_precedes_producer_work(monkeypatch, tmp_path, scenario):
    import capability_plan
    import db as stage_db
    from scope import parse_scope

    ingestion = script("ingest-repo.py")
    plan = {
        "source_revision": "a" * 40, "binding_generation": 1, "configuration_revision": 1,
        "configuration": {"capabilities": {"search": scenario != "search_disabled", "structure": True}},
    }
    monkeypatch.setenv("INGESTION_REGISTRY_ASSET_ID", str(uuid.uuid4()))
    monkeypatch.setenv("INGESTION_ATTEMPT_ID", str(uuid.uuid4()))
    monkeypatch.setenv("PRODUCT_CONTEXT_PLAN_JSON", json.dumps(plan))
    if scenario == "legacy_product":
        monkeypatch.delenv("PRODUCT_CONTEXT_PLAN_JSON")
    monkeypatch.setattr(stage_db, "get_connection", Mock)
    monkeypatch.setattr(stage_db, "create_index_run", lambda *args: str(uuid.uuid4()))
    started = []
    monkeypatch.setattr(stage_db, "start_stage", lambda *args, **kwargs: started.append(args[3]) or str(uuid.uuid4()))
    for method in ("verify_stage", "fail_stage", "complete_index_run"):
        monkeypatch.setattr(stage_db, method, lambda *args, **kwargs: None)

    def clone(_source, destination, **kwargs):
        assert kwargs == ({} if scenario in {"legacy_product", "personal"} else {"revision": plan["source_revision"]})
        (Path(destination) / ".git").mkdir()
        return True

    monkeypatch.setattr(ingestion, "git_clone", clone)
    monkeypatch.setattr(ingestion, "_get_commit_sha", lambda path: "b" * 40 if scenario == "revision_changed" else plan["source_revision"])
    embedding = Mock(return_value={"status": "complete", "index": "fixture", "vectors": 2})
    producers = Mock()
    monkeypatch.setattr(ingestion, "_run_embed_vectors", embedding)
    monkeypatch.setattr(capability_plan, "run_selected", producers)
    scope = parse_scope(
        {"visibility": "personal", "owner_sub": "member"} if scenario == "personal"
        else {"visibility": "product", "tenant_id": "tenant-a", "product_id": str(uuid.uuid4())}
    )
    if scenario == "revision_changed":
        with pytest.raises(ValueError, match="Source changed"):
            ingestion._ingest_registered_repo("fixture/service", str(tmp_path), scope)
        producers.assert_not_called()
    else:
        ingestion._ingest_registered_repo("fixture/service", str(tmp_path), scope)
        assert producers.call_count == (0 if scenario in {"legacy_product", "personal"} else 1)
    assert embedding.call_count == (0 if scenario in {"search_disabled", "revision_changed"} else 1)
    assert ("embed_vectors" in started) == bool(embedding.call_count)


def test_clone_materializes_admitted_revision(monkeypatch, tmp_path):
    ingestion = script("ingest-repo.py")
    execute = Mock()
    monkeypatch.setattr(ingestion.subprocess, "run", execute)
    assert ingestion.git_clone("https://github.com/fixture/service", str(tmp_path), revision="a" * 40)
    commands = [call.args[0] for call in execute.call_args_list]
    assert commands[1] == ["git", "-C", str(tmp_path), "fetch", "--depth=1", "origin", "a" * 40]
    assert commands[2] == ["git", "-C", str(tmp_path), "checkout", "--detach", "FETCH_HEAD"]
    execute.reset_mock()
    assert not ingestion.git_clone("https://github.com/fixture/service", str(tmp_path), revision="--upload-pack=untrusted")
    execute.assert_not_called()


def test_shared_snapshot_and_deduplicated_work(monkeypatch, tmp_path):
    import capability_plan
    import db as stage_db

    worker = script("sqs-worker.py")
    ingestion = script("ingest-repo.py")
    asset_id = str(uuid.uuid4())
    attempt_id = str(uuid.uuid4())
    plan = {
        "source_revision": "a" * 40, "configuration_revision": 1, "binding_generation": 1,
        "run_id": str(uuid.uuid5(uuid.UUID(attempt_id), asset_id)), "source_id": str(uuid.uuid4()),
        "configuration": {
            "capabilities": {"search": True, "structure": True, "documentation": True, "impact": False},
            "engines": {"structure": "scip-v1", "documentation": "markdown-v1"},
            "limits": {"compute_seconds": 60},
        },
    }
    job = {
        "source": "fixture/service", "content_type": "repo", "registry_asset_id": asset_id,
        "scope": {"visibility": "product", "tenant_id": "tenant-a", "product_id": str(uuid.uuid4())},
        "ingestion_attempt_id": attempt_id, "receipt_ticket": "fixture-ticket",
        "callback_grant": "fixture-authorized-by-gateway", "context_plan": plan,
    }
    file = tmp_path / "job.json"
    file.write_text(json.dumps(job))
    monkeypatch.setenv("INGESTION_JOB_FILE", str(file))
    monkeypatch.setattr(worker.job_client, "enabled", lambda: True)
    monkeypatch.setattr(worker.job_client, "job", lambda: job)
    monkeypatch.setattr(worker, "SQS_QUEUE_URL", "fixture-queue")
    monkeypatch.setattr(worker, "_mint_github_token", lambda: True)
    monkeypatch.setattr(worker, "update_dynamo_status", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker, "write_dynamo_run_record", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker, "safe_emit", lambda *args, **kwargs: None)
    acks = []
    monkeypatch.setattr(worker, "delete_sqs_message", acks.append)

    class Connection:
        def close(self):
            pass

    stages = {}
    monkeypatch.setattr(stage_db, "get_connection", Connection)
    monkeypatch.setattr(stage_db, "create_index_run", lambda *args: plan["run_id"])
    monkeypatch.setattr(stage_db, "start_stage", lambda _conn, _run, _repo, stage, **kw: stages.setdefault(stage, str(uuid.uuid4())))
    monkeypatch.setattr(stage_db, "verify_stage", lambda *args, **kwargs: None)
    monkeypatch.setattr(stage_db, "fail_stage", lambda *args, **kwargs: None)
    monkeypatch.setattr(stage_db, "complete_index_run", lambda *args: None)
    clones = []

    def clone(_ref, destination, *, revision):
        assert revision == plan["source_revision"]
        clones.append(destination)
        (Path(destination) / ".git").mkdir(parents=True)
        return True

    monkeypatch.setattr(ingestion, "git_clone", clone)
    monkeypatch.setattr(ingestion, "_get_commit_sha", lambda _path: plan["source_revision"])
    monkeypatch.setattr(ingestion, "_run_embed_vectors", lambda *args, **kwargs: {"status": "complete", "index": "fixture", "vectors": 2})
    received_snapshots = []

    def producer(*, snapshot, producer_version, source_hash, dependencies, **kwargs):
        received_snapshots.append(snapshot)
        return capability_plan.ProducerReceipt(
            artifact_ref="fixture://" + producer_version, publication_id=str(uuid.uuid4()),
            analyzed_revision=plan["source_revision"], producer_version=producer_version,
            source_hash=source_hash, dependencies=dependencies, verify=lambda: True,
        )

    run = capability_plan.run_selected
    monkeypatch.setattr(capability_plan, "run_selected", lambda snapshot, frozen, tracker, **_kwargs: run(
        snapshot, frozen, tracker, producers={"structure": producer, "documentation": producer},
        checkpoint_for=lambda **kwargs: None,
    ))

    def run_repo(_source, tags, steps, scope_env):
        for key, value in scope_env.items():
            monkeypatch.setenv(key, value)
        scratch = tmp_path / "snapshot"
        scratch.mkdir(exist_ok=True)
        result = ingestion._ingest_registered_repo("fixture/service", str(scratch), worker.parse_scope(job["scope"]))
        return result["worker_result"]

    monkeypatch.setattr(worker, "ingest_repo", run_repo)
    worker.main()
    assert acks == ["fixture-ticket"]
    assert len(clones) == 1
    assert received_snapshots == clones * 2
    assert set(stages) == {"clone", "embed_vectors", "scip_structural", "deepwiki"}
    job["context_plan"]["completed"] = True
    worker.main()
    assert len(clones) == 1
    assert acks == ["fixture-ticket", "fixture-ticket"]


def test_worker_loss_and_late_attempt(monkeypatch, tmp_path):
    import capability_plan
    import db as stage_db
    from stage_tracker import StageTracker

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "service.py").write_text("def service(): return 1\n")
    plan = {
        "source_revision": "a" * 40, "binding_generation": 1, "configuration_revision": 1,
        "configuration": {
            "capabilities": {"structure": True, "documentation": True, "impact": False},
            "engines": {"structure": "scip-v1", "documentation": "wiki-v1"},
            "limits": {"compute_seconds": 60},
        },
    }
    stages = []
    monkeypatch.setattr(stage_db, "create_index_run", lambda *args: "run-id")
    monkeypatch.setattr(stage_db, "start_stage", lambda *args, **kwargs: stages.append(args[3]) or str(uuid.uuid4()))
    monkeypatch.setattr(stage_db, "verify_stage", lambda *args, **kwargs: None)
    monkeypatch.setattr(stage_db, "fail_stage", lambda *args, **kwargs: None)
    publications = {}
    received = []

    def identity_key(identity):
        return tuple(sorted((name, json.dumps(value, sort_keys=True) if isinstance(value, dict) else value)
                            for name, value in identity.items()))

    def checkpoint_for(**identity):
        return publications.get(identity_key(identity))

    def producer(*, snapshot, producer_version, source_hash, dependencies, checkpoint, **kwargs):
        received.append((producer_version, checkpoint))
        if producer_version == "wiki-v1" and len(received) == 2:
            raise RuntimeError("worker lost after structural publication")
        publication_id = str(uuid.uuid4())
        identity = {
            "stage": "scip_structural" if producer_version == "scip-v1" else "deepwiki",
            "producer": "structure" if producer_version == "scip-v1" else "documentation",
            "producer_version": producer_version,
            "source_revision": plan["source_revision"], "source_hash": capability_plan.hash_source(snapshot),
            "configuration_revision": plan["configuration_revision"],
            "binding_generation": plan["binding_generation"],
            "dependencies": dependencies,
        }
        if identity["producer"] == "documentation":
            identity["implementation_sha256"] = capability_plan.documentation_fingerprint()
        publications[identity_key(identity)] = {"publication_id": publication_id, "artifacts": ["verified"]}
        return capability_plan.ProducerReceipt(
            artifact_ref="fixture://" + producer_version, publication_id=publication_id,
            analyzed_revision=plan["source_revision"], producer_version=producer_version,
            source_hash=source_hash, dependencies=dependencies, verify=lambda: True,
        )

    adapters = {"structure": producer, "documentation": producer}
    first = StageTracker(object(), "fixture/service")
    capability_plan.run_selected(str(snapshot), plan, first, adapters, checkpoint_for)
    structural_receipt = next(receipt["publication_id"] for identity, receipt in publications.items() if dict(identity)["producer"] == "structure")
    assert [result.status for result in first.results] == ["verified", "failed"]

    replay = StageTracker(object(), "fixture/service")
    capability_plan.run_selected(str(snapshot), plan, replay, adapters, checkpoint_for)
    assert replay.results[0].artifact_ref == structural_receipt
    assert len(received) == 3 and stages.count("scip_structural") == 1
    assert all(result.status == "verified" for result in replay.results)

    plan["binding_generation"] = 2
    late = StageTracker(object(), "fixture/service")
    capability_plan.run_selected(str(snapshot), plan, late, adapters, checkpoint_for)
    assert len(received) == 5 and stages.count("scip_structural") == 2
    (snapshot / "service.py").write_text("def service(): return 2\n")
    changed = StageTracker(object(), "fixture/service")
    capability_plan.run_selected(str(snapshot), plan, changed, adapters, checkpoint_for)
    assert len(received) == 7 and stages.count("scip_structural") == 3


def test_body_only_and_configuration_invalidation(monkeypatch, tmp_path):
    from dataclasses import replace

    import capability_plan
    import db as stage_db
    from stage_tracker import StageTracker

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    source = snapshot / "service.py"
    source.write_text("def service(): return 1\n")
    plan = {
        "source_revision": "a" * 40, "binding_generation": 1, "configuration_revision": 1,
        "configuration": {
            "capabilities": {"structure": True, "documentation": True, "impact": False},
            "engines": {"structure": "scip-v1", "documentation": "markdown-v1"},
            "limits": {"compute_seconds": 60},
        },
    }
    calls = []
    metrics = []
    publications = {}
    monkeypatch.setattr(stage_db, "create_index_run", lambda *args: str(uuid.uuid4()))
    monkeypatch.setattr(stage_db, "start_stage", lambda *args, **kwargs: str(uuid.uuid4()))
    monkeypatch.setattr(stage_db, "verify_stage", lambda *args, **kwargs: metrics.append(kwargs["metrics"]))
    monkeypatch.setattr(stage_db, "fail_stage", lambda *args, **kwargs: None)

    def identity_key(identity):
        return json.dumps(identity, sort_keys=True)

    def checkpoint_for(**identity):
        return publications.get(identity_key(identity))

    def producer(*, snapshot, producer_version, source_hash, dependencies, **kwargs):
        assert source_hash == capability_plan.hash_source(snapshot)
        publication_id = str(uuid.uuid4())
        calls.append((producer_version, source_hash, dependencies, plan["source_revision"]))
        identity = {
            "stage": "scip_structural" if producer_version.startswith("scip") else "deepwiki",
            "producer": "structure" if producer_version.startswith("scip") else "documentation",
            "producer_version": producer_version, "source_revision": plan["source_revision"],
            "source_hash": source_hash, "configuration_revision": plan["configuration_revision"],
            "binding_generation": plan["binding_generation"], "dependencies": dependencies,
        }
        if identity["producer"] == "documentation":
            identity["implementation_sha256"] = capability_plan.documentation_fingerprint()
        publications[identity_key(identity)] = {"publication_id": publication_id, "artifacts": ["verified"]}
        return capability_plan.ProducerReceipt(
            artifact_ref="fixture://" + producer_version, publication_id=publication_id,
            analyzed_revision=plan["source_revision"], producer_version=producer_version,
            source_hash=source_hash, dependencies=dependencies, verify=lambda: True,
        )

    def execute():
        tracker = StageTracker(object(), "fixture/service")
        capability_plan.run_selected(str(snapshot), plan, tracker, {
            "structure": producer, "documentation": producer,
        }, checkpoint_for)
        assert [item.status for item in tracker.results] == ["verified", "verified"]
        return tracker.results

    execute()
    original_structure = next(iter(publications.values()))["publication_id"]
    assert calls[1][2] == {"structure": original_structure}
    assert metrics[1]["structure_publication_id"] == original_structure
    assert metrics[1]["source_revision"] == "a" * 40
    execute()
    assert len(calls) == 2 and len(publications) == 2

    source.write_text("def service(): return 2\n")
    plan["source_revision"] = "b" * 40
    execute()
    assert len(calls) == 4 and calls[2][1] != calls[0][1]
    assert calls[3][2]["structure"] != original_structure
    assert metrics[-1]["source_revision"] == "b" * 40

    plan["configuration_revision"] = 2
    execute()
    assert len(calls) == 6 and calls[-1][2]["structure"] != calls[3][2]["structure"]
    assert metrics[-1]["configuration_revision"] == 2

    plan["configuration"]["engines"]["documentation"] = "markdown-v2"
    execute()
    assert len(calls) == 7 and calls[-1][0] == "markdown-v2"
    assert metrics[-1]["producer_version"] == "markdown-v2"

    before = len(calls)
    monkeypatch.setattr(capability_plan, "documentation_fingerprint", lambda: "f" * 64)
    execute()
    assert len(calls) == before + 1 and calls[-1][0] == "markdown-v2"
    assert calls[-1][2] == calls[-2][2]  # Unchanged structure is still reused.
    assert metrics[-1]["implementation_sha256"] == "f" * 64
    execute()
    assert len(calls) == before + 1

    execute()
    assert len(calls) == 8

    source.write_text("def service(): return 3\n")
    plan["source_revision"] = "c" * 40
    incompatible = StageTracker(object(), "fixture/service")

    def mismatched(**kwargs):
        return replace(producer(**kwargs), source_hash="0" * 64)

    capability_plan.run_selected(str(snapshot), plan, incompatible, {
        "structure": mismatched, "documentation": mismatched,
    }, checkpoint_for)
    assert [item.status for item in incompatible.results] == ["failed", "failed"]
    assert len(metrics) == 8


@pytest.mark.parametrize("failure", ["checkpoint", "producer"])
def test_partial_failure_revocation_and_disable(monkeypatch, tmp_path, failure):
    import capability_plan
    import db as stage_db

    worker = script("sqs-worker.py")
    ingestion = script("ingest-repo.py")
    plan = {
        "source_revision": "a" * 40, "configuration_revision": 1, "binding_generation": 1,
        "configuration": {
            "capabilities": {"search": True, "structure": True, "documentation": True, "impact": True},
            "engines": {"structure": "scip-v1", "documentation": "markdown-v1"},
            "limits": {"compute_seconds": 60},
        },
    }
    job = {
        "source": "fixture/service", "content_type": "repo", "registry_asset_id": str(uuid.uuid4()),
        "scope": {"visibility": "product", "tenant_id": "tenant-a", "product_id": str(uuid.uuid4())},
        "ingestion_attempt_id": str(uuid.uuid4()), "receipt_ticket": "fixture-ticket",
        "callback_grant": "fixture-authorized-by-gateway", "context_plan": plan,
    }
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps(job))
    monkeypatch.setenv("INGESTION_JOB_FILE", str(job_file))
    monkeypatch.setattr(worker.job_client, "enabled", lambda: True)
    monkeypatch.setattr(worker.job_client, "job", lambda: job)
    monkeypatch.setattr(worker, "SQS_QUEUE_URL", "fixture-queue")
    monkeypatch.setattr(worker, "_mint_github_token", lambda: True)
    status_updates = []
    monkeypatch.setattr(worker, "update_dynamo_status", lambda *args, **kwargs: status_updates.append((args, kwargs)))
    monkeypatch.setattr(worker, "write_dynamo_run_record", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker, "safe_emit", lambda *args, **kwargs: None)
    acknowledgements = []
    monkeypatch.setattr(worker, "delete_sqs_message", acknowledgements.append)

    class Connection:
        def close(self):
            pass

    stage_names = {}
    stage_results = {}

    def start_stage(_conn, _run, _repo, stage, **kwargs):
        stage_id = str(uuid.uuid4())
        stage_names[stage_id] = stage
        return stage_id

    monkeypatch.setattr(stage_db, "get_connection", Connection)
    monkeypatch.setattr(stage_db, "create_index_run", lambda *args: str(uuid.uuid4()))
    monkeypatch.setattr(stage_db, "start_stage", start_stage)
    monkeypatch.setattr(stage_db, "verify_stage", lambda _conn, stage_id, *args, **kwargs: stage_results.update({stage_names[stage_id]: "verified"}))
    monkeypatch.setattr(stage_db, "fail_stage", lambda _conn, stage_id, *args: stage_results.update({stage_names[stage_id]: "failed"}))
    monkeypatch.setattr(stage_db, "complete_index_run", lambda *args: None)

    def clone(_ref, destination, *, revision):
        assert revision == plan["source_revision"]
        (Path(destination) / ".git").mkdir(parents=True)
        (Path(destination) / "service.py").write_text("def service(): return 1\n")
        return True

    monkeypatch.setattr(ingestion, "git_clone", clone)
    monkeypatch.setattr(ingestion, "_get_commit_sha", lambda _path: plan["source_revision"])
    monkeypatch.setattr(ingestion, "_run_embed_vectors", lambda *args, **kwargs: {"status": "complete", "index": "fixture", "vectors": 2})
    producer_calls = []

    def producer(*, snapshot, producer_version, source_hash, dependencies, **kwargs):
        producer_calls.append(producer_version)
        if producer_version == "scip-v1":
            raise RuntimeError("structure producer failed")
        assert dependencies == {}
        return capability_plan.ProducerReceipt(
            artifact_ref="fixture://documentation", publication_id=str(uuid.uuid4()),
            analyzed_revision=plan["source_revision"], producer_version=producer_version,
            source_hash=source_hash, dependencies=dependencies, verify=lambda: True,
        )

    def checkpoint_for(**identity):
        if failure == "checkpoint" and identity["producer"] == "structure":
            raise RuntimeError("structure checkpoint unavailable")
        return None

    run = capability_plan.run_selected
    monkeypatch.setattr(capability_plan, "run_selected", lambda snapshot, frozen, tracker, **_kwargs: run(
        snapshot, frozen, tracker, producers={"structure": producer, "documentation": producer},
        checkpoint_for=checkpoint_for,
    ))

    def run_repo(_source, tags, steps, scope_env):
        for key, value in scope_env.items():
            monkeypatch.setenv(key, value)
        snapshot = tmp_path / "snapshot"
        snapshot.mkdir()
        return ingestion._ingest_registered_repo("fixture/service", str(snapshot), worker.parse_scope(job["scope"]))["worker_result"]

    monkeypatch.setattr(worker, "ingest_repo", run_repo)
    worker.main()

    assert acknowledgements == ["fixture-ticket"]
    assert status_updates[-1][0][2] == "partial"
    assert status_updates[-1][1]["steps"] == {
        "clone": "verified", "embed_vectors": "verified", "scip_structural": "failed", "deepwiki": "verified",
    }
    assert stage_results == status_updates[-1][1]["steps"]
    assert not any("assessment" in stage for stage in stage_names.values())
    assert producer_calls == (["markdown-v1"] if failure == "checkpoint" else ["scip-v1", "markdown-v1"])


@pytest.mark.parametrize("elapsed,documented", [(4000, True), (7201, False)])
def test_long_compute_budget_is_shared_and_still_expires(monkeypatch, tmp_path, elapsed, documented):
    from contextlib import contextmanager
    from types import SimpleNamespace
    import capability_plan
    from product_structure_producer import ProductJobAuthorizer

    (tmp_path / "service.py").write_text("def service(): return 1\n")
    clock = [0]
    monkeypatch.setattr(capability_plan.time, "monotonic", lambda: clock[0])
    observed, failures = [], []
    plan = {
        "source_revision": "a" * 40, "binding_generation": 1, "configuration_revision": 1,
        "configuration": {
            "capabilities": {"structure": True, "documentation": True, "impact": False},
            "engines": {"structure": "scip-v1", "documentation": "markdown-v1"},
            "limits": {"compute_seconds": 7200},
        },
    }

    class Tracker:
        @contextmanager
        def stage(self, name):
            yield SimpleNamespace(
                fail=lambda reason: failures.append((name, reason)),
                set_artifact=lambda value: None, set_metrics=lambda value: None,
                verify=lambda check: check(),
            )

    def producer(**args):
        observed.append((args["producer_version"], args["budget_seconds"]))
        if args["producer_version"] == "scip-v1":
            grant = ProductJobAuthorizer({"registry_asset_id": "asset", "ingestion_attempt_id": "attempt"}, args["budget_seconds"])
            assert grant.issue_parse("asset", "attempt").deadline_seconds == 7200
            assert grant.issue_parse("asset", "attempt").output_bytes_max == 1024**3
            assert grant.issue_publish("asset", "attempt").max_publish_bytes == 1024**3
            clock[0] += elapsed
        return capability_plan.ProducerReceipt(
            artifact_ref="fixture://source", publication_id=args["producer_version"],
            analyzed_revision=plan["source_revision"], producer_version=args["producer_version"],
            source_hash=args["source_hash"], dependencies=args["dependencies"], verify=lambda: True,
        )

    capability_plan.run_selected(str(tmp_path), plan, Tracker(),
                                 {"structure": producer, "documentation": producer}, lambda **kwargs: None)
    assert observed[0] == ("scip-v1", 7200)
    if documented:
        assert observed[1] == ("markdown-v1", 3200)
        assert failures == []
    else:
        assert len(observed) == 1
        assert failures == [("deepwiki", "Product Context compute deadline exceeded")]
