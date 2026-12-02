"""Product guide contract fixtures; client integration is added with the read paths."""

import hashlib
import json
import sys
import uuid
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "images" / "ingestion"))


def generated_guide(markdown, **identity):
    from guide_adapters import GeneratedGuide

    return GeneratedGuide(markdown, identity["source_revision"], identity["source_hash"])


def test_registered_pipeline_runs_structure_before_documentation(tmp_path, monkeypatch):
    import importlib.util
    from contextlib import contextmanager
    from types import SimpleNamespace

    import db
    import guide_adapters
    import job_client
    import product_structure_producer
    from capability_plan import ProducerReceipt
    from scope import IngestionScope
    from stage_tracker import StageContext

    script = Path(__file__).resolve().parents[2] / "images" / "ingestion" / "ingest-repo.py"
    spec = importlib.util.spec_from_file_location("ingest_repo_guides", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    plan = {"source_revision": "a" * 40, "binding_generation": 1, "configuration_revision": 1,
            "configuration": {"capabilities": {"search": False, "structure": True, "documentation": True, "impact": False},
                              "engines": {"structure": "scip-v1", "documentation": "markdown-v1"},
                              "limits": {"compute_seconds": 60}}}
    monkeypatch.setenv("INGESTION_REGISTRY_ASSET_ID", "asset-a")
    monkeypatch.setenv("INGESTION_ATTEMPT_ID", "attempt-a")
    monkeypatch.setenv("PRODUCT_CONTEXT_PLAN_JSON", json.dumps(plan))
    monkeypatch.setattr(db, "get_connection", Mock())
    monkeypatch.setattr(job_client, "enabled", lambda: False)
    (tmp_path / ".git").mkdir()
    (tmp_path / "service.py").write_text("def service():\n    return 1\n")
    monkeypatch.setattr(module, "git_clone", lambda *args, **kwargs: True)
    monkeypatch.setattr(module, "_get_commit_sha", lambda *args: plan["source_revision"])

    class Tracker:
        def __init__(self, *args, **kwargs):
            self.results = []
            self.run_id = "run-a"

        @contextmanager
        def stage(self, name):
            current = StageContext(name)
            yield current
            self.results.append(SimpleNamespace(stage=name, status="verified" if current._verified else "failed"))

        def finalize(self):
            pass

    monkeypatch.setattr(module, "StageTracker", Tracker)
    calls = []

    def produce(kind, **kwargs):
        calls.append((kind, kwargs["dependencies"]))
        return ProducerReceipt(artifact_ref=f"publication:{kind}-a", publication_id=f"{kind}-a",
                               analyzed_revision=plan["source_revision"], producer_version=kwargs["producer_version"],
                               source_hash=kwargs["source_hash"], dependencies=kwargs["dependencies"], verify=lambda: True)

    monkeypatch.setattr(product_structure_producer, "produce_structure", partial(produce, "structure"))
    monkeypatch.setattr(guide_adapters, "publish_guide", partial(produce, "documentation"))
    result = module._ingest_registered_repo("fixture/service", str(tmp_path),
                                          IngestionScope(visibility="product", tenant_id="tenant-a", product_id="product-a"))
    assert calls == [("structure", {}), ("documentation", {"structure": "structure-a"})]
    assert result["worker_result"]["steps"] == {"clone": "verified", "scip_structural": "verified", "deepwiki": "verified"}


def test_generation_consumes_frozen_body_not_repository_cache(tmp_path, monkeypatch):
    import requests
    from capability_plan import hash_source
    from guide_adapters import generate_snapshot_guide

    source = tmp_path / "service.py"
    inputs = []

    def model_response(url, **kwargs):
        assert url == "http://model.invalid/v1/chat/completions"
        assert kwargs["allow_redirects"] is False
        payload = kwargs["json"]
        assert "repo_url" not in payload and "token" not in payload
        assert payload["model"] == "wiki-model"
        snapshot_input = json.loads(payload["messages"][1]["content"])
        inputs.append(snapshot_input)
        expected = "1: def serve():\n2:     return 0" if len(inputs) == 1 else "1: def serve():\n2:     return 1"
        assert snapshot_input["files"] == [{"path": "service.py", "content": expected}]
        markdown = f"## Behavior\nReturns {len(inputs) - 1}. [source](service.py#L1-L2)"
        return Mock(status_code=200, json=lambda: {"choices": [{"finish_reason": "stop", "message": {"content": markdown}}]})

    monkeypatch.setattr(requests, "post", model_response)
    generated = []
    for value in (0, 1):
        source.write_text(f"def serve():\n    return {value}\n")
        source_hash = hash_source(str(tmp_path))
        result = generate_snapshot_guide(snapshot=str(tmp_path), source_revision=f"revision-{value}",
                                         source_hash=source_hash, budget_seconds=15,
                                         base_url="http://model.invalid/v1", model="wiki-model")
        assert result.source_hash == source_hash and result.analyzed_revision == f"revision-{value}"
        assert inputs[-1]["source_hash"] == source_hash
        generated.append(result)
    assert "Returns 0." in generated[0].markdown
    assert "Returns 1." in generated[1].markdown and "Returns 0." not in generated[1].markdown
    assert inputs[0]["source_hash"] != inputs[1]["source_hash"]


def test_snapshot_generation_excludes_git_links_and_nontext(tmp_path, monkeypatch):
    import requests
    from capability_plan import hash_source
    from guide_adapters import generate_snapshot_guide

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "service.py").write_text("return 1\n")
    (snapshot / "binary").write_bytes(b"\0binary")
    (snapshot / ".git").mkdir()
    (snapshot / ".git" / "config").write_text("private-git-metadata")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("outside-snapshot")
    (snapshot / "linked-file").symlink_to(outside / "private.txt")
    (snapshot / "linked-directory").symlink_to(outside, target_is_directory=True)
    post = Mock(return_value=Mock(status_code=200, json=lambda: {"choices": [{
        "finish_reason": "stop", "message": {"content": "## Usage\n[source](service.py#L1)"},
    }]}))
    monkeypatch.setattr(requests, "post", post)
    result = generate_snapshot_guide(snapshot=str(snapshot), source_revision="revision-a", source_hash=hash_source(str(snapshot)),
                                    budget_seconds=15, base_url="http://model.invalid", model="wiki-model")
    content = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])
    assert content["files"] == [{"path": "service.py", "content": "1: return 1"}]
    assert result.omitted_files == 1


def test_large_repository_generates_bounded_guide_with_explicit_coverage(tmp_path, monkeypatch):
    import requests
    from capability_plan import hash_source
    from guide_adapters import generate_snapshot_guide

    (tmp_path / "data.csv").write_text("large dataset\n" * 30000)
    (tmp_path / "README.md").write_text("# Service\n")
    (tmp_path / "service.py").write_text("def serve():\n    return 1\n")
    post = Mock(return_value=Mock(status_code=200, json=lambda: {"choices": [{
        "finish_reason": "stop", "message": {"content": "## Service\n[source](service.py#L1-L2)"},
    }]}))
    monkeypatch.setattr(requests, "post", post)
    result = generate_snapshot_guide(snapshot=str(tmp_path), source_revision="revision-a",
                                    source_hash=hash_source(str(tmp_path)), budget_seconds=15,
                                    base_url="http://model.invalid", model="wiki-model")
    payload = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])
    assert [item["path"] for item in payload["files"]] == ["README.md", "service.py"]
    assert payload["omitted_files"] == result.omitted_files == 1
    assert sum(len(item["content"].encode()) for item in payload["files"]) <= 256 * 1024


@pytest.mark.parametrize("result_kind", ["bare_prose", "wrong_revision", "wrong_hash"])
def test_unqualified_generation_cannot_be_stamped_current(tmp_path, monkeypatch, result_kind):
    import job_client
    from capability_plan import hash_source
    from guide_adapters import GeneratedGuide, publish_guide

    (tmp_path / "service.py").write_text("def serve():\n    return 1\n")
    source_hash = hash_source(str(tmp_path))
    stale = "## Behavior\nReturns zero. [source](service.py#L1-L2)"
    result = {
        "bare_prose": stale,
        "wrong_revision": GeneratedGuide(stale, "old-revision", source_hash),
        "wrong_hash": GeneratedGuide(stale, "current-revision", "0" * 64),
    }[result_kind]
    monkeypatch.setattr(job_client, "job", lambda: {
        "registry_asset_id": "asset-a", "ingestion_attempt_id": "attempt-a",
        "scope": {"tenant_id": "tenant-a", "product_id": "product-a"},
    })
    admit = Mock()
    objects = Mock()
    monkeypatch.setattr(job_client, "call", admit)
    monkeypatch.setattr(job_client, "ObjectClient", objects)
    with pytest.raises(RuntimeError, match="did not analyze the frozen snapshot"):
        publish_guide(snapshot=str(tmp_path), source_revision="current-revision", source_hash=source_hash,
                      configuration_revision=1, binding_generation=1, producer_version="markdown-v1",
                      dependencies={}, budget_seconds=15, checkpoint=None,
                      generate=lambda **kwargs: result, bucket="fixture")
    admit.assert_not_called()
    objects.assert_not_called()


@pytest.mark.parametrize("failure", ["unavailable", "truncated", "changed", "oversized", "exhausted"])
def test_snapshot_generation_fails_closed(tmp_path, monkeypatch, failure):
    import requests
    from capability_plan import hash_source
    from guide_adapters import generate_snapshot_guide

    source = tmp_path / "service.py"
    source.write_text("return 1\n" if failure != "oversized" else "x" * (4 * 1024 * 1024 + 1))
    source_hash = hash_source(str(tmp_path))

    def model_response(*args, **kwargs):
        if failure == "changed":
            source.write_text("return 2\n")
        return Mock(status_code=503 if failure == "unavailable" else 200, json=lambda: {"choices": [{
            "finish_reason": "length" if failure == "truncated" else "stop", "message": {"content": "## Behavior\n[source](service.py#L1)"},
        }]})

    post = Mock(side_effect=model_response)
    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(RuntimeError):
        generate_snapshot_guide(snapshot=str(tmp_path), source_revision="revision-a", source_hash=source_hash,
                                budget_seconds=0 if failure == "exhausted" else 15,
                                base_url="http://model.invalid", model="wiki-model")
    if failure in ("oversized", "exhausted"):
        post.assert_not_called()


def test_scoped_sections_and_clients(tmp_path):
    from guide_adapters import build_sections

    snapshots = []
    for product in ("one", "two"):
        snapshot = tmp_path / product
        snapshot.mkdir()
        (snapshot / "service.py").write_text(f"def serve():\n    return '{product}'\n")
        snapshots.append(snapshot)
    markdown = "## Usage\nCall serve() [source](service.py#L1-L2)\n## Unsupported\nNo source."
    first = build_sections(str(snapshots[0]), markdown, source_id="product-one:source-a",
                           source_revision="revision-a", producer_version="deepwiki-v1",
                           configuration_revision=1)
    second = build_sections(str(snapshots[1]), markdown, source_id="product-two:source-b",
                            source_revision="revision-b", producer_version="deepwiki-v1",
                            configuration_revision=1)
    assert first["coverage"] == {"status": "partial", "omitted_uncited_sections": 1}
    assert [section["order"] for section in first["sections"]] == [1]
    assert {section["source_id"] for section in first["sections"]} == {"product-one:source-a"}
    assert first["sections"][0]["producer_version"] == "deepwiki-v1"
    citation = first["sections"][0]["citations"][0]
    source = (snapshots[0] / "service.py").read_bytes()
    assert (citation["start"], citation["end"], citation["sha256"], citation["source_revision"]) == (
        0, len(source), hashlib.sha256(source).hexdigest(), "revision-a")
    assert second["sections"][0]["citations"][0]["sha256"] != citation["sha256"]


def test_uncited_or_outside_snapshot_cannot_become_source_evidence(tmp_path):
    from guide_adapters import build_sections

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "inside.py").write_text("first\nsecond\n")
    (tmp_path / "outside.py").write_text("outside\n")
    (snapshot / "linked.py").symlink_to(tmp_path / "outside.py")
    markdown = ("## Claimed source\n[outside](../outside.py#L1)\n"
                "## Linked source\n[outside](linked.py#L1)\n"
                "## Missing line\n[outside](inside.py#L3)\n"
                "## Admitted\n[inside](inside.py#L2)")
    result = build_sections(str(snapshot), markdown, source_id="product:source",
                            source_revision="r1", producer_version="deepwiki-v1",
                            configuration_revision=1)
    assert [section["title"] for section in result["sections"]] == ["Admitted"]
    assert result["coverage"]["omitted_uncited_sections"] == 3
    assert result["sections"][0]["citations"][0]["start"] == len("first\n")


def test_body_only_refresh_updates_explanations(tmp_path, monkeypatch):
    import job_client
    import requests
    from capability_plan import hash_source
    from guide_adapters import build_sections, generate_snapshot_guide, publish_guide

    snapshot = tmp_path / "source"
    snapshot.mkdir()
    source = snapshot / "service.py"
    original = b"def serve():\n    return 'old behavior'\n"
    updated = b"def serve():\n    return 'new behavior'\n"
    markdown = "## Behavior\nThe service returns old behavior. [source](service.py#L1-L2)"
    source.write_bytes(original)
    before = build_sections(str(snapshot), markdown, source_id="asset-a",
                            source_revision="revision-a", producer_version="markdown-v1",
                            configuration_revision=1)["sections"][0]
    source.write_bytes(updated)
    markdown = "## Behavior\nThe service returns new behavior. [source](service.py#L1-L2)"
    after = build_sections(str(snapshot), markdown, source_id="asset-a",
                           source_revision="revision-b", producer_version="markdown-v1",
                           configuration_revision=1)["sections"][0]
    assert original.splitlines()[0] == updated.splitlines()[0]
    assert "old behavior" in before["body"] and "old behavior" not in after["body"]
    assert "new behavior" in after["body"] and after["source_revision"] == "revision-b"
    assert "return 'new behavior'" not in after["body"]
    assert "return 'new behavior'" in after["source_excerpts"][0]["text"]
    assert after["citations"][0]["sha256"] == hashlib.sha256(updated).hexdigest()
    assert before["citations"][0]["sha256"] != after["citations"][0]["sha256"]
    assert after["citations"][0]["source_revision"] == "revision-b"
    assert source.read_bytes() == updated

    work = {"registry_asset_id": "asset-a", "ingestion_attempt_id": "attempt-b",
            "scope": {"visibility": "product", "tenant_id": "tenant-a", "product_id": "product-a"}}
    monkeypatch.setattr(job_client, "job", lambda: work)
    stored = {}
    admissions = []

    class Objects:
        def put_object(self, *, Bucket, Key, Body):
            stored[(Bucket, Key)] = Body

        def head_object(self, *, Bucket, Key):
            return {"ContentLength": len(stored[(Bucket, Key)]), "VersionId": "version-b"}

    monkeypatch.setattr(job_client, "ObjectClient", Objects)
    monkeypatch.setattr(job_client, "call", lambda operation, args: admissions.append(args) or
                        {"publication_id": "publication-b"})

    def model_response(*args, **kwargs):
        frozen = json.loads(kwargs["json"]["messages"][1]["content"])
        assert frozen["files"] == [{"path": "service.py", "content": "1: def serve():\n2:     return 'new behavior'"}]
        return Mock(status_code=200, json=lambda: {"choices": [{"finish_reason": "stop", "message": {"content": markdown}}]})

    monkeypatch.setattr(requests, "post", model_response)
    receipt = publish_guide(snapshot=str(snapshot), source_revision="revision-b", binding_generation=1,
                            configuration_revision=1, producer_version="markdown-v1",
                            source_hash=hash_source(str(snapshot)), dependencies={}, budget_seconds=15,
                            checkpoint=None, bucket="content-bucket",
                            generate=partial(generate_snapshot_guide, base_url="http://model.invalid", model="wiki-model"))
    published = admissions[0]["records"][0]
    assert receipt.publication_id == "publication-b" and receipt.verify()
    assert published["payload"]["body"] == after["body"]
    assert published["payload"]["source_revision"] == "revision-b"
    assert published["evidence_refs"][0]["sha256"] == hashlib.sha256(updated).hexdigest()


@pytest.mark.asyncio
async def test_partial_engine_failure_and_untrusted_content(tmp_path, fake_zoekt):
    from capability_plan import run_selected
    from guide_adapters import build_sections

    snapshot = tmp_path / "product"
    snapshot.mkdir()
    (snapshot / "service.py").write_text("def available(): return 'source-searchable'\n")
    plan = {"source_revision": "a" * 40, "binding_generation": 1, "configuration_revision": 1,
            "configuration": {"capabilities": {"structure": False, "documentation": True, "impact": False},
                              "engines": {"documentation": "markdown-v1"}, "limits": {"compute_seconds": 60}}}
    stages = []

    class Stage:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def fail(self, reason):
            stages.append(reason)

    class Tracker:
        def stage(self, name):
            assert name == "deepwiki"
            return Stage()

    def unavailable(**_kwargs):
        raise RuntimeError("documentation backend unavailable")

    run_selected(str(snapshot), plan, Tracker(), {"documentation": unavailable}, lambda **_identity: None)
    assert stages == ["Product documentation stage unavailable"]
    assert "source-searchable" in (snapshot / "service.py").read_text()
    fake_zoekt.seed("product/service", "service.py", (snapshot / "service.py").read_text())
    hits = await fake_zoekt.search("source-searchable", repo_ids=["product/service"])
    assert len(hits) == 1 and hits[0].data["file"] == "service.py"
    assert await fake_zoekt.search("source-searchable", repo_ids=["another-product/service"]) == []
    available = build_sections(str(snapshot), "## Source\n[code](service.py#L1)", source_id="asset-a",
                               source_revision=plan["source_revision"], producer_version="markdown-v1",
                               configuration_revision=1)
    assert available["sections"][0]["citations"][0]["start"] == 0
    assert available["coverage"]["status"] == "complete"


def test_hostile_source_is_display_data_not_an_instruction(tmp_path):
    from guide_adapters import build_sections

    snapshot = tmp_path / "product"
    snapshot.mkdir()
    hostile = '<svg onload="window.attack()"></svg>'
    (snapshot / "service.py").write_text(hostile + "\n")
    result = build_sections(str(snapshot), "## Guide\n[source](service.py#L1)", source_id="asset-a",
                            source_revision="rev-a", producer_version="markdown-v1", configuration_revision=1)
    assert hostile not in result["sections"][0]["body"]
    assert hostile in result["sections"][0]["source_excerpts"][0]["text"]
    assert result["sections"][0]["citations"][0]["sha256"] == hashlib.sha256(
        (hostile + "\n").encode()).hexdigest()


def test_qualified_guide_publication_uses_versioned_source_artifact(monkeypatch, tmp_path):
    import job_client
    from capability_plan import hash_source
    from guide_adapters import publish_guide

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "app.py").write_text("def serve():\n    return 'ok'\n")
    work = {"registry_asset_id": "asset-a", "ingestion_attempt_id": "attempt-a",
            "scope": {"visibility": "product", "tenant_id": "tenant-a", "product_id": "product-a"}}
    monkeypatch.setattr(job_client, "job", lambda: work)
    stored = {}
    admissions = []

    class Objects:
        def put_object(self, *, Bucket, Key, Body):
            stored[(Bucket, Key)] = Body

        def head_object(self, *, Bucket, Key):
            return {"ContentLength": len(stored[(Bucket, Key)]), "VersionId": "version-a"}

    monkeypatch.setattr(job_client, "ObjectClient", Objects)
    monkeypatch.setattr(job_client, "call", lambda operation, args: admissions.append((operation, args)) or
                        {"publication_id": "publication-a"})
    receipt = publish_guide(snapshot=str(snapshot), source_revision="revision-a", binding_generation=2,
                            configuration_revision=3, producer_version="markdown-v1",
                            source_hash=hash_source(str(snapshot)), dependencies={}, budget_seconds=15, checkpoint=None,
                            bucket="content-bucket", generate=lambda **identity: generated_guide("## Usage\nSee [code](app.py#L1-L2)", **identity))
    operation, admitted = admissions[0]
    assert operation == "understanding.admit"
    assert admitted["producer"] == "documentation" and admitted["binding_generation"] == 2
    assert admitted["records"][0]["native_ref"] == {
        "tenant_id": "tenant-a", "product_id": "product-a", "source_id": "asset-a",
        "native_id": "asset-a:1", "native_revision": "revision-a"}
    assert admitted["records"][0]["payload"]["source_paths"] == ["app.py"]
    assert admitted["records"][0]["payload"]["dependencies"] == {}
    assert admitted["records"][0]["evidence_refs"] == [{**admitted["artifacts"][0],
                                                        "start": 0, "end": len(stored[next(iter(stored))])}]
    assert "/assets/asset-a/attempts/attempt-a/guides/" in admitted["artifacts"][0]["object_key"]
    assert receipt.verify() and receipt.publication_id == "publication-a"


def test_incremental_resume_without_repo_write(monkeypatch, tmp_path):
    import job_client
    from capability_plan import documentation_fingerprint, hash_source, run_selected
    from guide_adapters import publish_guide

    snapshot = tmp_path / "repo"
    snapshot.mkdir()
    (snapshot / "service.py").write_text("def service():\n    return 1\n")
    source_before = (snapshot / "service.py").read_bytes()
    plan = {"source_revision": "a" * 40, "binding_generation": 1, "configuration_revision": 1,
            "configuration": {"capabilities": {"structure": False, "documentation": True, "impact": False},
                              "engines": {"documentation": "markdown-v1"}, "limits": {"compute_seconds": 60}}}
    work = {"registry_asset_id": str(uuid.uuid4()), "ingestion_attempt_id": str(uuid.uuid4()),
            "scope": {"visibility": "product", "tenant_id": "tenant-a", "product_id": "product-a"}}
    monkeypatch.setattr(job_client, "job", lambda: work)
    uploads = {}
    admissions = []
    generated = []
    checkpoints = {}

    class Objects:
        def put_object(self, *, Bucket, Key, Body):
            uploads[(Bucket, Key)] = Body

        def head_object(self, *, Bucket, Key):
            return {"ContentLength": len(uploads[(Bucket, Key)]), "VersionId": "version-a"}

    def admit(operation, body):
        assert operation == "understanding.admit"
        assert body["records"][0]["evidence_refs"][0]["end"] == len(source_before)
        admissions.append(body)
        return {"publication_id": "publication-a"}

    class Stage:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def set_artifact(self, artifact):
            self.artifact = artifact

        def set_metrics(self, metrics):
            self.metrics = metrics

        def verify(self, check):
            assert check()
            return True

        def fail(self, reason):
            raise AssertionError(reason)

    class Tracker:
        def __init__(self):
            self.reused = []
            self.stages = []

        def stage(self, name):
            self.stages.append(name)
            return Stage()

        def reuse_verified(self, name, publication):
            self.reused.append((name, publication))

    def generate(**identity):
        assert identity["budget_seconds"] > 0
        generated.append(True)
        return generated_guide("## How to use\n[source](service.py#L1-L2)", **identity)

    def producer(**kwargs):
        return publish_guide(**kwargs, source_revision=plan["source_revision"],
                             binding_generation=plan["binding_generation"],
                             generate=generate, bucket="content-bucket")

    def checkpoint_for(**identity):
        return checkpoints.get(tuple(sorted((key, str(value)) for key, value in identity.items())))

    monkeypatch.setattr(job_client, "ObjectClient", Objects)
    monkeypatch.setattr(job_client, "call", admit)
    tracker = Tracker()
    run_selected(str(snapshot), plan, tracker, {"documentation": producer}, checkpoint_for)
    assert tracker.stages == ["deepwiki"]
    identity = {"stage": "deepwiki", "producer": "documentation", "producer_version": "markdown-v1",
                "source_revision": plan["source_revision"], "source_hash": hash_source(str(snapshot)),
                "configuration_revision": 1, "binding_generation": 1, "dependencies": {},
                "implementation_sha256": documentation_fingerprint()}
    checkpoints[tuple(sorted((key, str(value)) for key, value in identity.items()))] = {
        "publication_id": "publication-a", "artifacts": admissions[0]["artifacts"]}
    replay = Tracker()
    run_selected(str(snapshot), plan, replay, {"documentation": producer}, checkpoint_for)
    assert replay.reused == [("deepwiki", "publication-a")]
    assert replay.stages == [] and len(admissions) == len(generated) == len(uploads) == 1
    assert admissions[0]["records"][0]["coverage"]["status"] == "complete"
    assert admissions[0]["artifacts"][0]["sha256"] == hashlib.sha256(source_before).hexdigest()
    assert (snapshot / "service.py").read_bytes() == source_before
    assert sorted(path.name for path in snapshot.iterdir()) == ["service.py"]


def test_incompatible_guide_checkpoint_is_not_reused(tmp_path):
    from capability_plan import ProducerReceipt, hash_source, run_selected

    snapshot = tmp_path / "repo"
    snapshot.mkdir()
    (snapshot / "service.py").write_text("def service(): return 1\n")
    plan = {"source_revision": "a" * 40, "binding_generation": 1, "configuration_revision": 1,
            "configuration": {"capabilities": {"structure": False, "documentation": True, "impact": False},
                              "engines": {"documentation": "markdown-v1"}, "limits": {"compute_seconds": 60}}}
    frozen = {"source_revision": plan["source_revision"], "source_hash": hash_source(str(snapshot)),
              "producer_version": "markdown-v1", "binding_generation": 1, "configuration_revision": 1}
    runs = []

    def producer(**kwargs):
        runs.append(kwargs)
        return ProducerReceipt(artifact_ref="fixture://new", publication_id="new-publication",
                               analyzed_revision=plan["source_revision"], producer_version=kwargs["producer_version"],
                               source_hash=kwargs["source_hash"], dependencies={}, verify=lambda: True)

    class Stage:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def set_artifact(self, artifact):
            pass

        def set_metrics(self, metrics):
            pass

        def verify(self, check):
            return check()

    class Tracker:
        def __init__(self):
            self.reused = []

        def stage(self, name):
            return Stage()

        def reuse_verified(self, name, publication):
            self.reused.append(publication)

    def checkpoint_for(**identity):
        return {"publication_id": "old-publication", "artifacts": ["verified"]} if all(
            identity[key] == value for key, value in frozen.items()) else None

    for change in ({"configuration_revision": 2}, {"binding_generation": 2}, {"source_revision": "b" * 40}):
        changed = {**plan, **change}
        plan.update(change)
        tracker = Tracker()
        run_selected(str(snapshot), changed, tracker, {"documentation": producer}, checkpoint_for)
        assert not tracker.reused
    assert len(runs) == 3
