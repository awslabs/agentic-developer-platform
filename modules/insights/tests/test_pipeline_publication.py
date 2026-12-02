"""Independent source oracle for pipeline-history Parquet and its sealed export manifest."""

import base64
import copy
import hashlib
import io
import json
import pathlib
import sys
import unittest

import jsonschema
import pyarrow.parquet as parquet

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from insights import results
from insights.pipelines import publisher
from test_results_read import TIME as BUSINESS_TIME, fixture as business_fixture, shared_policy


SCHEMA = pathlib.Path(__file__).resolve().parents[1] / "schemas/pipeline-history-v1.json"
BATCH_ID = "123e4567-e89b-42d3-a456-426614174001"
WINDOW = {"start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"}
SOURCE_KEY = ('{"CellID":"example-cell","TenantID":"example-tenant",'
              '"ProjectID":"example-project","Tool":"gitlab",'
              '"ConnectionID":"example-gitlab","Scope":"example-scope"}')


def digest(content):
    return hashlib.sha256(content).hexdigest()


def source_page(*, revision="source-r2", status="failed", generation=2, batch_digest="b" * 64, native_id="7"):
    normalized = {"id": "gitlab:GitlabPipeline:1:" + native_id, "Status": "DONE",
                  "Result": "SUCCESS" if status == "success" else "FAILURE",
                  "OriginalStatus": status, "OriginalResult": "", "Name": "independently-read-pipeline"}
    native = {"id": int(native_id), "status": status}
    normalized_bytes = json.dumps(normalized, separators=(",", ":")).encode()
    native_bytes = json.dumps(native, separators=(",", ":")).encode()
    item_digest = digest(normalized_bytes + native_bytes + revision.encode())
    manifest_digest = batch_digest
    identity = {"tenant_id": "example-tenant", "project_id": "example-project",
                "source_connection_id": "example-gitlab", "record_type": "cicd_pipelines",
                "record_id": native_id, "record_revision": revision}
    observation = {
        "schema_version": "devlake-observation/1.0",
        "mapping_version": "devlake-observation/1.0",
        "subject_ref": identity, "source_ref": identity.copy(),
        "source_native_key": {"CellID": "example-cell", "TenantID": "example-tenant",
                              "ProjectID": "example-project", "Tool": "gitlab",
                              "ConnectionID": "example-gitlab", "Scope": "example-scope",
                              "Kind": "cicd_pipelines", "NativeID": native_id},
        "source_revision": revision,
        "source_snapshot": {"batch_id": BATCH_ID, "generation": generation,
                            "manifest_sha256": manifest_digest, "item_sha256": item_digest},
        "binding": {"id": "example-binding", "generation": 2, "revision": 1},
        "raw_data_origin": {"_raw_data_table": "_raw_gitlab_api_pipeline_details",
                            "_raw_data_params": '{"connectionId":1}', "_raw_data_id": 23},
        "native_bytes": base64.b64encode(native_bytes).decode(), "native_sha256": digest(native_bytes),
        "normalized_bytes": base64.b64encode(normalized_bytes).decode(),
        "normalized_sha256": digest(normalized_bytes),
        "field_map_version": "example-map", "source_schema_version": "example-schema",
        "source_policy_version": "example-policy", "relationships": [],
        "resolved_relationships": [], "observation_status": "observation_only",
    }
    envelope = {
        "envelope_version": 1, "identity": identity.copy(), "realm_id": "example-realm",
        "realm_revision": 2, "descriptor_digest": "c" * 64,
        "required_policies": [
            {"ref": "example-source-policy", "revision": 1, "visibility": "shared",
             "audience_expression": "example-audience"},
            {"ref": "example-project-policy", "revision": 2, "visibility": "shared",
             "audience_expression": "example-audience"}],
        "dependency_identities": [identity.copy()],
        "dependency_versions": [{"identity": identity.copy(), "revision": 2,
                                 "metadata_digest": "d" * 64}],
        "audience": "shared",
    }
    descriptor = {"schema_version": "evidence-policy/1.0",
                  "observation_sha256": digest(publisher._go_json(observation)),
                  "item_sha256": item_digest, "envelope": envelope, "descriptor_sha256": ""}
    descriptor["descriptor_sha256"] = digest(publisher._go_json(descriptor))
    return {"page": {"batch_id": BATCH_ID, "manifest_sha256": manifest_digest,
                     "schema_version": "devlake-observation/1.0",
                     "mapping_version": "devlake-observation/1.0",
                     "items": [{"item_sha256": item_digest, "observation": observation}],
                     "complete": True}, "policies": [descriptor]}, normalized, native


class MemoryStorage:
    def __init__(self):
        self.objects = {}
        self.writes = 0
        self.before_put = None
        self.after_put = None

    def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch=None, IfMatch=None):
        if (IfNoneMatch == "*" and (Bucket, Key) in self.objects
                or IfMatch is not None and (Bucket, Key) not in self.objects
                or IfMatch is not None and digest(self.objects[Bucket, Key]) != IfMatch):
            error = RuntimeError("immutable object already exists")
            error.response = {"Error": {"Code": "PreconditionFailed"}}
            raise error
        if self.before_put is not None:
            self.before_put(Key)
        self.writes += 1
        self.objects[Bucket, Key] = Body
        if self.after_put is not None:
            self.after_put(Key)

    def get_object(self, *, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            error = RuntimeError("not found")
            error.response = {"Error": {"Code": "NoSuchKey"}}
            raise error
        return {"Body": io.BytesIO(self.objects[Bucket, Key]), "ETag": digest(self.objects[Bucket, Key])}


class PipelinePublicationTest(unittest.TestCase):
    def test_independent_source_publications_keep_separate_monotonic_pointers(self):
        from insights.pipelines.reader import PipelineReader
        storage = MemoryStorage()
        other = SOURCE_KEY.replace('"Tool":"gitlab"', '"Tool":"github"').replace('example-scope', '123')
        versions = {}
        for key, generation in ((SOURCE_KEY, 5), (other, 1), (SOURCE_KEY, 6), (other, 2)):
            page = source_page(generation=generation)[0]
            page["page"]["items"], page["policies"] = [], []
            data, manifest = publisher.project_batch(
                [page], tenant_id="example-tenant", project_id="example-project", cell_id="example-cell",
                generation=generation, window=WINDOW, observed_at=WINDOW["end"], source_keys=[key])
            version = publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
            pointer = publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
            self.assertEqual(pointer["dataset_version"], version)
            self.assertEqual(pointer["sources"], [key])
            versions[key] = version
            with self.assertRaises(PermissionError):
                publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: False)
        self.assertNotEqual(versions[SOURCE_KEY], versions[other])
        for key in (SOURCE_KEY, other):
            result = PipelineReader(storage, "example-bucket", "secret").read(
                tenant_id="example-tenant", viewer_id="viewer", product_id="product", project_id="example-project",
                sources=[key], start=WINDOW["start"], end=WINDOW["end"], authorized=lambda: True)
            self.assertEqual(result["coverage"]["sources"], [key])
            self.assertEqual(result["items"], [])

    def test_real_mixed_github_export_publishes_only_pipeline_rows(self):
        from insights.pipelines.reader import PipelineReader

        fixture = pathlib.Path(__file__).resolve().parents[1] / "poc/devlake/cmd/collector-worker/internal/collection/testdata/github-pipeline-export.json"
        exported = json.loads(fixture.read_text())
        observations = [item["observation"] for item in exported["page"]["items"]]
        self.assertEqual({observation["source_native_key"]["Kind"] for observation in observations},
                         {"repository", "issue", "pull_request", "cicd_pipelines", "cicd_tasks"})
        sources = sorted({publisher._source_key(observation["source_native_key"])
                          for observation in observations})
        data, manifest = publisher.project_batch(
            [exported], tenant_id="tenant", project_id="project", cell_id="cell",
            generation=2, window=WINDOW, observed_at=WINDOW["end"], source_keys=sources)
        self.assertEqual(manifest["row_count"], 1)
        storage = MemoryStorage()
        publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
        publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
        page = PipelineReader(storage, "example-bucket", "test-secret").read(
            tenant_id="tenant", viewer_id="example-viewer", product_id="example-product",
            project_id="project", sources=sources, start=WINDOW["start"], end=WINDOW["end"],
            authorized=lambda: True)
        self.assertEqual(len(page["items"]), 1)
        pipeline = page["items"][0]
        self.assertEqual((pipeline["provider"], pipeline["native_id"], pipeline["status"], pipeline["result"]),
                         ("github", "github:GithubRun:opaque-github:42:91:1", "DONE", "SUCCESS"))
        self.assertEqual((pipeline["original_status"], pipeline["original_result"]), ("completed", "success"))

        for field, value in (("raw_data_origin", {"_raw_data_table": "_raw_gitlab_api_jobs"}),
                             ("field_map_version", "unknown-mapping")):
            with self.subTest(invalid_job_field=field):
                invalid = copy.deepcopy(exported)
                for item, descriptor in zip(invalid["page"]["items"], invalid["policies"]):
                    observation = item["observation"]
                    if observation["source_native_key"]["Kind"] != "cicd_tasks":
                        continue
                    observation[field] = value
                    descriptor["observation_sha256"] = digest(publisher._go_json(observation))
                    descriptor["descriptor_sha256"] = ""
                    descriptor["descriptor_sha256"] = digest(publisher._go_json(descriptor))
                with self.assertRaisesRegex(ValueError, "GitHub job provenance"):
                    publisher.project_batch(
                        [invalid], tenant_id="tenant", project_id="project", cell_id="cell",
                        generation=2, window=WINDOW, observed_at=WINDOW["end"], source_keys=sources)

    def test_github_attempt_rows_keep_history_without_job_dashboard_rows(self):
        from insights.pipelines.reader import PipelineReader

        github_source = (SOURCE_KEY.replace('"Tool":"gitlab"', '"Tool":"github"')
                         .replace('"example-gitlab"', '"example-github"')
                         .replace('"example-scope"', '"42"'))
        exported, _, _ = source_page()
        exported["page"]["items"] = []
        exported["policies"] = []
        for attempt, job in ((1, False), (1, True), (2, False)):
            page, _, _ = source_page(revision=f"attempt-{attempt}-{'job' if job else 'run'}")
            item = page["page"]["items"][0]
            observation = item["observation"]
            key = observation["source_native_key"]
            key.update(Tool="github", ConnectionID="example-github", Scope="42",
                       Kind="cicd_tasks" if job else "cicd_pipelines",
                       NativeID=(f"github:GithubJob:example-github:42:91:{attempt}:501" if job
                                 else f"github:GithubRun:example-github:42:91:{attempt}"))
            identity = observation["subject_ref"]
            identity.update(source_connection_id="example-github", record_id=key["NativeID"],
                            record_type=key["Kind"])
            observation["source_ref"] = identity.copy()
            native = {"id": 501, "run_id": 91, "run_attempt": attempt, "status": "skipped"} if job else {
                "id": 91, "run_attempt": attempt, "repository": {"id": 42},
                "status": "completed", "conclusion": "failure" if attempt == 1 else "success"}
            normalized = {"id": "github:GithubJob:17:91:501" if job else "github:GithubRun:17:42:91",
                          "Name": "independent-actions-run", "Status": "DONE",
                          "Url": (f"https://api.github.com/repos/example-org/ci-repo/actions/runs/91"
                                  f"/attempts/{attempt}" if attempt == 2 else
                                  "https://api.github.com/repos/example-org/ci-repo/actions/runs/91"),
                          "Result": "FAILURE" if attempt == 1 else "SUCCESS",
                          "OriginalStatus": native["status"].upper(),
                          "OriginalResult": native.get("conclusion", "").upper()}
            for name, value in (("native", native), ("normalized", normalized)):
                body = json.dumps(value, separators=(",", ":")).encode()
                observation[name + "_bytes"] = base64.b64encode(body).decode()
                observation[name + "_sha256"] = digest(body)
            observation["raw_data_origin"]["_raw_data_table"] = (
                "_raw_github_api_jobs" if job else "_raw_github_api_runs")
            observation["field_map_version"] = "github-actions-v1"
            item["item_sha256"] = digest(key["NativeID"].encode())
            observation["source_snapshot"]["item_sha256"] = item["item_sha256"]
            descriptor = page["policies"][0]
            envelope = descriptor["envelope"]
            envelope["identity"] = identity.copy()
            envelope["dependency_identities"] = [identity.copy()]
            envelope["dependency_versions"][0]["identity"] = identity.copy()
            descriptor["item_sha256"] = item["item_sha256"]
            descriptor["observation_sha256"] = digest(publisher._go_json(observation))
            descriptor["descriptor_sha256"] = ""
            descriptor["descriptor_sha256"] = digest(publisher._go_json(descriptor))
            exported["page"]["items"].append(item)
            exported["policies"].append(descriptor)

        data, manifest = publisher.project_batch(
            [exported], tenant_id="example-tenant", project_id="example-project",
            cell_id="example-cell", generation=2, window=WINDOW,
            observed_at=WINDOW["end"], source_keys=[github_source],
        )
        self.assertEqual(manifest["row_count"], 2)
        storage = MemoryStorage()
        publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
        def interrupt(key):
            if key.endswith("published.json"):
                raise RuntimeError("publication interrupted")

        storage.before_put = interrupt
        with self.assertRaisesRegex(RuntimeError, "publication interrupted"):
            publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
        self.assertNotIn(("example-bucket", "pipelines/v1/example-tenant/example-project/published.json"), storage.objects)
        storage.before_put = None
        publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
        publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
        result = PipelineReader(storage, "example-bucket", "test-secret").read(
            tenant_id="example-tenant", viewer_id="example-viewer", product_id="example-product",
            project_id="example-project", sources=[github_source], start=WINDOW["start"],
            end=WINDOW["end"], authorized=lambda: True,
        )
        self.assertEqual({entry["native_id"] for entry in result["items"]}, {
            "github:GithubRun:example-github:42:91:1", "github:GithubRun:example-github:42:91:2"})
        self.assertEqual({entry["original_result"] for entry in result["items"]}, {"failure", "success"})
        self.assertEqual({entry["original_status"] for entry in result["items"]}, {"completed"})
        self.assertEqual({(entry["source_ref"]["run_id"], entry["source_ref"]["run_attempt"])
                          for entry in result["items"]}, {("91", 1), ("91", 2)})
        self.assertEqual({entry["url"] for entry in result["items"]}, {
            "https://github.com/example-org/ci-repo/actions/runs/91/attempts/1",
            "https://github.com/example-org/ci-repo/actions/runs/91/attempts/2"})

    def test_partial_or_revoked_export_retains_previous_complete_pointer(self):
        storage = MemoryStorage()
        scope = dict(tenant_id="example-tenant", project_id="example-project",
                     cell_id="example-cell", window=WINDOW, observed_at=WINDOW["end"],
                     source_keys=[SOURCE_KEY])
        previous_page, _, _ = source_page(generation=1)
        data, manifest = publisher.project_batch([previous_page], generation=1, **scope)
        publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
        previous = publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
        pointer_key = "pipelines/v1/example-tenant/example-project/published.json"
        previous_bytes = storage.objects["example-bucket", pointer_key]
        next_page, _, _ = source_page(generation=2, batch_digest="d" * 64)

        for failure in ("partial_child", "grant_revoked"):
            with self.subTest(failure=failure):
                page = copy.deepcopy(next_page)
                allowed = {"current": True}
                if failure == "partial_child":
                    page["page"]["complete"] = False

                def fetch_page(cursor, rows, size):
                    if failure == "grant_revoked":
                        allowed["current"] = False
                    return page

                writes = storage.writes
                with self.assertRaises((ValueError, PermissionError)):
                    publisher.stage_completed_export(
                        fetch_page=fetch_page,
                        confirmed_receipt=lambda: {"batch_id": BATCH_ID, "content_digest": "d" * 64, "items": 1},
                        current_authority=lambda: allowed["current"], storage=storage,
                        bucket="example-bucket", generation=2, **scope,
                    )
                self.assertEqual(storage.writes, writes)
                self.assertEqual(storage.objects["example-bucket", pointer_key], previous_bytes)
                self.assertEqual(json.loads(previous_bytes), previous)

    def test_independent_selection_owns_complete_coverage(self):
        exported, _, _ = source_page()
        selected = [SOURCE_KEY, SOURCE_KEY.replace('"example-scope"', '"second-scope"')]
        data, manifest = publisher.project_batch(
            [exported], tenant_id="example-tenant", project_id="example-project",
            cell_id="example-cell", generation=2, window=WINDOW,
            observed_at=WINDOW["end"], source_keys=selected,
        )
        self.assertEqual(manifest["sources"], sorted(selected))
        self.assertEqual(manifest["row_count"], 1)
        storage = MemoryStorage()
        publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
        pointer = publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
        self.assertEqual(pointer["sources"], sorted(selected))

    def test_binding_pins_cover_empty_sources_and_reject_mismatched_observations(self):
        from insights.pipelines.reader import PipelineReader

        exported, _, _ = source_page()
        selected = [SOURCE_KEY, *(SOURCE_KEY.replace('"example-scope"', f'"scope-{index}"') for index in range(1, 20))]
        pins = {
            source: {"id": "example-binding" if source == SOURCE_KEY else f"binding-{index}", "generation": 2, "revision": 1}
            for index, source in enumerate(selected)
        }
        arguments = dict(tenant_id="example-tenant", project_id="example-project", cell_id="example-cell",
                         generation=2, window=WINDOW, observed_at=WINDOW["end"], source_keys=selected)
        data, manifest = publisher.project_batch([exported], **arguments, source_bindings=pins)
        jsonschema.validate(manifest, json.loads(SCHEMA.read_text()))
        storage = MemoryStorage()
        publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
        publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
        response = PipelineReader(storage, "example-bucket", "example-secret").read(
            tenant_id="example-tenant", project_id="example-project", product_id="example-product",
            viewer_id="example-viewer", sources=selected, start=WINDOW["start"], end=WINDOW["end"], authorized=lambda: True,
        )
        self.assertEqual(response["coverage"]["source_bindings"], pins)
        self.assertEqual(response["coverage"]["input_receipts"], [{"batch_id": BATCH_ID, "content_digest": "b" * 64}])
        self.assertEqual(len(response["items"]), 1)
        for invalid in ({}, {**pins, "foreign": pins[SOURCE_KEY]}, {**pins, SOURCE_KEY: {**pins[SOURCE_KEY], "revision": 7}},
                        {**pins, selected[1]: pins[SOURCE_KEY]}, {**pins, SOURCE_KEY: {**pins[SOURCE_KEY], "generation": True}}):
            with self.subTest(pins=invalid), self.assertRaises(ValueError):
                publisher.project_batch([exported], **arguments, source_bindings=invalid)

    def test_feed_qualified_pipeline_source_preserves_receipt_binding(self):
        exported, _, _ = source_page()
        qualified = {**json.loads(SOURCE_KEY), "FeedMode": "pipeline.runs.v1", "BindingGeneration": 2}
        source = publisher._source_key(qualified)
        pins = {source: {"id": "example-binding", "generation": 2, "revision": 1}}
        arguments = dict(tenant_id="example-tenant", project_id="example-project", cell_id="example-cell",
                         generation=2, window=WINDOW, observed_at=WINDOW["end"], source_keys=[source])
        _, manifest = publisher.project_batch([exported], **arguments, source_bindings=pins)
        self.assertEqual(manifest["source_bindings"], pins)
        self.assertEqual(manifest["sources"], [source])
        with self.assertRaises(ValueError):
            publisher.project_batch([exported], **arguments, source_bindings={source: {**pins[source], "generation": 3}})

    def test_real_feed_qualified_go_export_passes_publication_binding_check(self):
        fixture = pathlib.Path(__file__).resolve().parents[1] / "poc/devlake/cmd/collector-worker/internal/collection/testdata/github-pipeline-feed-export.json"
        exported = json.loads(fixture.read_text())
        source = publisher._source_key({
            "CellID": "cell", "TenantID": "tenant", "ProjectID": "project", "Tool": "github",
            "ConnectionID": "opaque-github", "Scope": "42", "FeedMode": "pipeline.runs.v1", "BindingGeneration": 3,
        })
        binding = {"id": "github-binding", "generation": 3, "revision": 4}
        for item in exported["page"]["items"]:
            self.assertEqual(item["observation"]["binding"], binding)
        arguments = dict(tenant_id="tenant", project_id="project", cell_id="cell", generation=2,
                         window=WINDOW, observed_at=WINDOW["end"], source_keys=[source])
        _, manifest = publisher.project_batch([exported], **arguments, source_bindings={source: binding})
        self.assertEqual(manifest["row_count"], 1)
        self.assertEqual(manifest["source_bindings"], {source: binding})
        for field, value in (("id", "foreign"), ("generation", 4), ("revision", 5)):
            message = "ambiguous source selection" if field == "generation" else "differs from admitted binding"
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, message):
                publisher.project_batch([exported], **arguments, source_bindings={source: {**binding, field: value}})

    def test_real_go_export_projects_native_pipeline_fields(self):
        fixture = pathlib.Path(__file__).resolve().parents[1] / "poc/devlake/cmd/collector-worker/internal/collection/testdata/pipeline-export.json"
        exported = json.loads(fixture.read_text())
        sources = [publisher._source_key(item["observation"]["source_native_key"])
                   for item in exported["page"]["items"]]
        data, manifest = publisher.project_batch(
            [exported], tenant_id="tenant", project_id="project", cell_id="cell",
            generation=2, window=WINDOW, observed_at=WINDOW["end"], source_keys=sources)
        records = parquet.read_table(io.BytesIO(data)).to_pylist()
        self.assertEqual(manifest["row_count"], 2)
        self.assertEqual([(row["provider"], row["status"], row["result"], row["original_status"],
                           row["original_result"], row["raw_data_id"]) for row in records],
                         [("gitlab", "DONE", "FAILURE", "failed", "", 21),
                          ("jenkins", "DONE", "FAILURE", "false", "UNSTABLE", 21)])
        self.assertEqual(records[0]["native_id"], "gitlab:GitlabPipeline:1:7")
        self.assertEqual(records[1]["native_id"], "jenkins:JenkinsBuild:1:api#7")
        self.assertEqual(records[0]["raw_data_table"], "_raw_gitlab_api_builds")
        self.assertEqual(records[1]["raw_data_table"], "_raw_jenkins_api_builds")
        descriptor = exported["policies"][0]
        descriptor["descriptor_sha256"] = digest(publisher._go_json(
            {name: value for name, value in descriptor.items() if name != "descriptor_sha256"}))
        with self.assertRaisesRegex(ValueError, "descriptor digest"):
            publisher.project_batch([exported], tenant_id="tenant", project_id="project", cell_id="cell",
                                    generation=2, window=WINDOW, observed_at=WINDOW["end"], source_keys=sources)

    def test_complete_snapshots_preserve_unchanged_rows_and_apply_removals(self):
        storage = MemoryStorage()
        scope = dict(tenant_id="example-tenant", project_id="example-project", cell_id="example-cell",
                     window=WINDOW, observed_at=WINDOW["end"], source_keys=[SOURCE_KEY])
        manifests = []
        for generation, records in enumerate(([("7", "failed"), ("8", "failed")],
                                              [("7", "failed"), ("8", "failed")],
                                              [("7", "success"), ("8", "failed")],
                                              [("8", "failed")], []), start=1):
            exported = source_page(generation=generation)[0]
            exported["page"]["items"], exported["policies"] = [], []
            for native_id, status in records:
                row = source_page(generation=generation, native_id=native_id, status=status)[0]
                exported["page"]["items"].extend(row["page"]["items"])
                exported["policies"].extend(row["policies"])
            if generation == 4:
                exported["page"]["items"].append({"item_sha256": "e" * 64,
                                                 "removal_reason": "absent_in_complete_source"})
            data, manifest = publisher.project_batch([exported], generation=generation, **scope)
            publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
            pointer = publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
            visible = storage.objects["example-bucket", "pipelines/v1/example-tenant/example-project/datasets/" +
                                      pointer["dataset_version"] + "/pipelines.parquet"]
            self.assertEqual([(row["native_id"], row["original_status"])
                              for row in parquet.read_table(io.BytesIO(visible)).to_pylist()], records)
            manifests.append(manifest)
        for old in reversed(manifests[:-1]):
            self.assertEqual(publisher.publish_version(storage, "example-bucket", manifest=old,
                                                      authorize=lambda: True), pointer)

    def test_pipeline_publication_preserves_business_context(self):
        storage = MemoryStorage()
        prefix = "results/v1/example-tenant/example-project/"
        snapshot = business_fixture()
        policy = shared_policy(snapshot)
        for key, document in (("published.json", snapshot), ("policy.json", policy)):
            storage.put_object(Bucket="example-bucket", Key=prefix + key,
                               Body=json.dumps(document).encode(), ContentType="application/json")

        def legacy_document(key):
            return json.load(storage.get_object(Bucket="example-bucket", Key=prefix + key)["Body"])

        reader = results.ResultsReader(
            lambda tenant, project: legacy_document("published.json"),
            lambda tenant, project, viewer: (tenant, project, viewer) ==
                ("example-tenant", "example-project", "example-viewer"),
            "example-cursor-secret",
            read_policy=lambda tenant, project: legacy_document("policy.json"),
            can_read_policy=lambda tenant, project, viewer, document: True)
        arguments = dict(tenant_id="example-tenant", viewer_id="example-viewer",
                         project_id="example-project", product_id="example-product", as_of=BUSINESS_TIME)
        before = reader.read(**arguments)
        original_objects = {key: body for key, body in storage.objects.items() if key[1].startswith(prefix)}
        exported, _, _ = source_page()
        data, manifest = publisher.project_batch(
            [exported], tenant_id="example-tenant", project_id="example-project",
            cell_id="example-cell", generation=2, window=WINDOW,
            observed_at="2026-10-02T01:00:00Z", source_keys=[SOURCE_KEY])
        version = publisher.store_projected_batch(storage, "example-bucket",
                                                  parquet_bytes=data, manifest=manifest)
        publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
        after = reader.read(**arguments)
        schema = json.loads((SCHEMA.parent / "results/v1/business_context.schema.json").read_text())
        jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(after)
        self.assertEqual(before, after)
        self.assertEqual(after["schema_version"], "results/1.0")
        self.assertEqual(after["work_count"], 1)
        self.assertEqual(after["cost_by_currency"], {"USD": "10.00"})
        self.assertEqual(after["unallocated_by_currency"], {"USD": "10.00"})
        self.assertEqual({key: body for key, body in storage.objects.items() if key[1].startswith(prefix)},
                         original_objects)
        self.assertEqual(json.loads(storage.objects["example-bucket",
                         "pipelines/v1/example-tenant/example-project/published.json"])["dataset_version"],
                         version)

    def test_rejected_inputs_and_complete_empty_export(self):
        arguments = dict(tenant_id="example-tenant", project_id="example-project",
                         cell_id="example-cell", generation=2, window=WINDOW,
                         observed_at="2026-10-02T01:00:00Z", source_keys=[SOURCE_KEY])
        original, _, _ = source_page()
        scenarios = ("foreign-source", "foreign-tenant", "corrupt-payload", "corrupt-policy",
                     "policy-identity", "incomplete", "capped-page", "capped-bytes")
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                exported = copy.deepcopy(original)
                observation = exported["page"]["items"][0]["observation"]
                if scenario == "foreign-source":
                    observation["source_native_key"]["ConnectionID"] = "other-connection"
                elif scenario == "foreign-tenant":
                    observation["source_native_key"]["TenantID"] = "other-tenant"
                elif scenario == "corrupt-payload":
                    observation["normalized_sha256"] = "0" * 64
                    exported["policies"][0]["observation_sha256"] = digest(publisher._go_json(observation))
                    exported["policies"][0]["descriptor_sha256"] = ""
                    exported["policies"][0]["descriptor_sha256"] = digest(publisher._go_json(exported["policies"][0]))
                elif scenario == "corrupt-policy":
                    exported["policies"][0]["descriptor_sha256"] = "0" * 64
                elif scenario == "policy-identity":
                    exported["policies"][0]["envelope"]["identity"]["record_id"] = "other"
                elif scenario == "incomplete":
                    exported["page"]["complete"] = False
                elif scenario == "capped-page":
                    exported["page"]["items"] *= publisher.MAX_PAGE_ROWS + 1
                else:
                    observation["normalized_bytes"] = "A" * publisher.MAX_PAGE_BYTES
                storage = MemoryStorage()
                options = dict(fetch_page=lambda cursor, limit, byte_limit: exported,
                               confirmed_receipt=lambda: {"batch_id": BATCH_ID,
                                   "content_digest": "b" * 64, "items": 1},
                               current_authority=lambda: True, storage=storage,
                               bucket="example-bucket", **arguments)
                with self.assertRaises((ValueError, PermissionError)):
                    publisher.stage_completed_export(**options)
                self.assertEqual(storage.writes, 0)

        for scenario in ("revoked", "capped-receipt", "invalid-source"):
            with self.subTest(scenario=scenario):
                storage = MemoryStorage()
                options = dict(fetch_page=lambda cursor, limit, byte_limit: original,
                               confirmed_receipt=lambda: {"batch_id": BATCH_ID,
                                   "content_digest": "b" * 64,
                                   "items": publisher.MAX_BATCH_ROWS + 1 if scenario == "capped-receipt" else 1},
                               current_authority=lambda: scenario != "revoked", storage=storage,
                               bucket="example-bucket", **arguments)
                if scenario == "invalid-source":
                    options["source_keys"] = ["example-gitlab/example-scope"]
                with self.assertRaises((ValueError, PermissionError)):
                    publisher.stage_completed_export(**options)
                self.assertEqual(storage.writes, 0)

        empty = {"page": {"batch_id": BATCH_ID, "manifest_sha256": "b" * 64,
                          "schema_version": "devlake-observation/1.0",
                          "mapping_version": "devlake-observation/1.0", "items": [],
                          "complete": True}, "policies": []}
        storage = MemoryStorage()
        data, manifest = publisher.project_batch([empty], **arguments)
        self.assertEqual(manifest["row_count"], 0)
        self.assertEqual(parquet.read_table(io.BytesIO(data)).num_rows, 0)
        version = publisher.stage_completed_export(
            fetch_page=lambda cursor, limit, byte_limit: empty,
            confirmed_receipt=lambda: {"batch_id": BATCH_ID, "content_digest": "b" * 64, "items": 0},
            current_authority=lambda: True, storage=storage, bucket="example-bucket", **arguments)
        self.assertEqual(version, digest(publisher._encoded(manifest)))
        self.assertEqual(storage.writes, 2)
        self.assertEqual(publisher.publish_version(storage, "example-bucket", manifest=manifest,
                                                   authorize=lambda: True)["generation"], 2)

    def test_replay_and_pointer_recovery(self):
        prefix = "pipelines/v1/example-tenant/example-project/"
        scope = dict(tenant_id="example-tenant", project_id="example-project",
                     cell_id="example-cell", window=WINDOW, observed_at="2026-10-02T01:00:00Z",
                     source_keys=[SOURCE_KEY])
        for boundary in ("before", "after"):
            with self.subTest(boundary=boundary):
                storage = MemoryStorage()
                exported, _, _ = source_page(generation=1)
                original, initial = publisher.project_batch([exported], generation=1, **scope)
                publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=original,
                                                manifest=initial)
                prior = publisher.publish_version(storage, "example-bucket", manifest=initial,
                                                  authorize=lambda: True)
                exported, _, _ = source_page(generation=2, revision="source-r3", status="success",
                                             batch_digest="d" * 64)
                updated, candidate = publisher.project_batch([exported], generation=2, **scope)
                publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=updated,
                                                manifest=candidate)

                def interrupt(key):
                    if key == prefix + "published.json":
                        raise RuntimeError("process interrupted")

                if boundary == "before":
                    storage.before_put = interrupt
                else:
                    storage.after_put = interrupt
                with self.assertRaisesRegex(RuntimeError, "process interrupted"):
                    publisher.publish_version(storage, "example-bucket", manifest=candidate,
                                              authorize=lambda: True)
                storage.before_put = storage.after_put = None
                visible = json.loads(storage.objects["example-bucket", prefix + "published.json"])
                self.assertEqual(visible["dataset_version"],
                                 prior["dataset_version"] if boundary == "before"
                                 else digest(publisher._encoded(candidate)))
                self.assertEqual(json.loads(storage.objects["example-bucket", prefix + "pending.json"])["state"],
                                 "pending")
                with self.assertRaises(PermissionError):
                    publisher.reconcile_pending(storage, "example-bucket", tenant_id=scope["tenant_id"],
                                                project_id=scope["project_id"], authorize=lambda: False)
                self.assertEqual(publisher.reconcile_pending(storage, "example-bucket",
                    tenant_id=scope["tenant_id"], project_id=scope["project_id"],
                    authorize=lambda: True)["generation"], 2)
                self.assertEqual(json.loads(storage.objects["example-bucket", prefix + "pending.json"])["state"],
                                 "completed")
                self.assertIsNone(publisher.reconcile_pending(storage, "example-bucket",
                    tenant_id=scope["tenant_id"], project_id=scope["project_id"], authorize=lambda: True))
                self.assertEqual(len(storage.objects), 6)

    def test_replay_and_newest_generation_pointer(self):
        storage = MemoryStorage()
        exported, _, _ = source_page()
        observed_at = "2026-10-02T01:00:00Z"
        arguments = dict(tenant_id="example-tenant", project_id="example-project",
                         cell_id="example-cell", window=WINDOW, observed_at=observed_at,
                         source_keys=[SOURCE_KEY])
        exported, _, _ = source_page(generation=1)
        old_data, old_manifest = publisher.project_batch([exported], generation=1, **arguments)
        publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=old_data, manifest=old_manifest)
        old_pointer = publisher.publish_version(storage, "example-bucket", manifest=old_manifest,
                                                authorize=lambda: True)
        self.assertEqual(old_pointer["generation"], 1)
        exported, _, _ = source_page(generation=2, revision="source-r3", status="success",
                                     batch_digest="d" * 64)
        newer_data, newer_manifest = publisher.project_batch([exported], generation=2, **arguments)
        publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=newer_data,
                                        manifest=newer_manifest)
        new_pointer = publisher.publish_version(storage, "example-bucket", manifest=newer_manifest,
                                                authorize=lambda: True)
        self.assertEqual(new_pointer["generation"], 2)
        self.assertEqual(publisher.publish_version(storage, "example-bucket", manifest=old_manifest,
                                                  authorize=lambda: True), new_pointer)
        self.assertEqual(publisher.publish_version(storage, "example-bucket", manifest=newer_manifest,
                                                  authorize=lambda: True), new_pointer)
        self.assertEqual(json.loads(storage.objects["example-bucket",
                    "pipelines/v1/example-tenant/example-project/published.json"]), new_pointer)
        self.assertEqual(parquet.read_table(io.BytesIO(newer_data)).num_rows, 1)
        self.assertEqual(parquet.read_table(io.BytesIO(old_data)).num_rows, 1)
        self.assertEqual(parquet.read_table(io.BytesIO(newer_data)).to_pylist()[0]["original_status"], "success")
        self.assertEqual(parquet.read_table(io.BytesIO(newer_data)).to_pylist()[0]["source_revision"], "source-r3")

    def test_completed_export_handoff_checks_receipt_and_current_authority(self):
        exported, _, _ = source_page()
        storage = MemoryStorage()
        calls = []

        def fetch_page(cursor, limit, byte_limit):
            calls.append((cursor, limit, byte_limit))
            return exported

        options = dict(fetch_page=fetch_page, confirmed_receipt=lambda: {
            "batch_id": BATCH_ID, "content_digest": "b" * 64, "items": 1},
            current_authority=lambda: True, storage=storage, bucket="example-bucket",
            tenant_id="example-tenant", project_id="example-project", cell_id="example-cell",
            generation=2, window=WINDOW, observed_at="2026-10-02T01:00:00Z",
            source_keys=[SOURCE_KEY])
        version = publisher.stage_completed_export(**options)
        self.assertEqual(len(storage.objects), 2)
        self.assertEqual(calls, [("", publisher.MAX_PAGE_ROWS, publisher.MAX_PAGE_BYTES)])
        self.assertEqual(publisher.stage_completed_export(**options), version)
        options["confirmed_receipt"] = lambda: {"batch_id": BATCH_ID,
                                                 "content_digest": "a" * 64, "items": 1}
        with self.assertRaisesRegex(ValueError, "differs from completed"):
            publisher.stage_completed_export(**options)
        options["current_authority"] = lambda: False
        with self.assertRaises(PermissionError):
            publisher.stage_completed_export(**options)
        self.assertEqual(len(storage.objects), 2)

    def test_completed_batch_publication(self):
        exported, normalized, native = source_page()
        data, manifest = publisher.project_batch(
            [exported], tenant_id="example-tenant", project_id="example-project",
            cell_id="example-cell", generation=2, window=WINDOW,
            observed_at="2026-10-02T01:00:00Z", source_keys=[SOURCE_KEY])
        jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text()),
                                        format_checker=jsonschema.FormatChecker()).validate(manifest)
        records = parquet.read_table(io.BytesIO(data)).to_pylist()
        self.assertEqual(len(records), manifest["row_count"])
        self.assertEqual(records[0]["native_id"], str(native["id"]))
        self.assertEqual(records[0]["status"], normalized["Status"])
        self.assertEqual(records[0]["result"], normalized["Result"])
        self.assertEqual(records[0]["original_status"], normalized["OriginalStatus"])
        self.assertEqual(json.loads(records[0]["normalized_json"]), normalized)
        self.assertEqual(records[0]["raw_data_id"], 23)
        self.assertEqual(records[0]["source_revision"], "source-r2")
        self.assertEqual(records[0]["native_sha256"], digest(json.dumps(native, separators=(",", ":")).encode()))
        self.assertEqual(manifest["batches"][0]["manifest_sha256"], "b" * 64)
        self.assertEqual(manifest["objects"][0]["sha256"], digest(data))
        storage = MemoryStorage()
        version = publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
        self.assertEqual(len(storage.objects), 2)
        self.assertTrue(all("pipelines/v1/example-tenant/example-project/datasets/" + version in key
                            for _, key in storage.objects))
        self.assertEqual(publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data,
                                                        manifest=manifest), version)
        self.assertEqual(len(storage.objects), 2)


if __name__ == "__main__":
    unittest.main()
