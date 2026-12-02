"""Real-process Jenkins observations through OCI inspection and both consumers."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path

from modules.insights.tests.devlake_poc.test_closure_campaign import ClosureReceiptTests

ROOT = Path(__file__).resolve().parents[4]


def image_layout(directory, binary, assets, revision):
    spec = importlib.util.spec_from_file_location("execution_build", ROOT / "modules/connectors/devlake/scripts/build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    layer = directory / "component.tar"
    build.write_layer(binary, assets, layer, "api")
    blobs = directory / "blobs/sha256"
    blobs.mkdir(parents=True)

    def blob(raw):
        digest = hashlib.sha256(raw).hexdigest()
        (blobs / digest).write_bytes(raw)
        return {"digest": "sha256:" + digest, "size": len(raw)}

    config = {"os": "linux", "architecture": "amd64", "config": {
        "Entrypoint": ["/usr/local/bin/connector-api"], "Labels": {"org.opencontainers.image.revision": revision}}}
    manifest = {"schemaVersion": 2, "config": blob(json.dumps(config).encode()),
                "layers": [blob(b"controlled-base-layer"), blob(layer.read_bytes())]}
    descriptor = blob(json.dumps(manifest).encode())
    (directory / "index.json").write_text(json.dumps({"manifests": [descriptor]}))
    return descriptor["digest"]


def exercise_consumers(execution, operation, bindings, directory, binary, assets):
    import provider_fixture_source
    import publish
    import source_reader
    import verify_campaign

    fixture = ClosureReceiptTests()
    fixture.setUp()
    try:
        revision = execution["pages"][0]["runtime"]["customization_commit"]
        image_digest = image_layout(directory, binary, assets, revision)
        fixture.manifest["source_revision"] = revision
        fixture.manifest["component_digests"]["connector"] = image_digest[7:]
        for phase in ("pilot", "s08"):
            fixture.manifest[phase]["source_revision"] = revision
            fixture.manifest[phase]["component_digests"] = fixture.manifest["component_digests"]
        pins = verify_campaign._pilot_pins(fixture.manifest)
        for reference in fixture.manifest["criteria"].values():
            document = json.loads(fixture.by_artifact[reference["ref"]])
            document.update(pins)
            raw = json.dumps(document).encode()
            fixture.by_artifact[reference["ref"]] = raw
            reference["sha256"] = hashlib.sha256(raw).hexdigest()
        cleanup_ref = fixture.manifest["delivery_cleanup_receipt"]
        cleanup = json.loads(fixture.by_artifact[cleanup_ref["ref"]])
        cleanup["source_revision"] = revision
        raw = json.dumps(cleanup).encode()
        fixture.by_artifact[cleanup_ref["ref"]] = raw
        cleanup_ref["sha256"] = hashlib.sha256(raw).hexdigest()
        request = execution["pages"][0]["runtime"]["request"]
        base = "https://gateway.example.test/v1/products/" + request["product_id"] + "/projects/" + request["project_id"]
        native_url = "https://jenkins.example.test/jenkins/job/team%20space/job/api/api/json"
        config = {"source_revision": revision, "allowed_hosts": ["gateway.example.test", "jenkins.example.test"],
                  "gateway": {**{key: request[key] for key in ("tenant_id", "product_id", "project_id", "operation_id", "binding_id")},
                              "profile_url": base, "authorization": "Bearer separate-observer-session"},
                  "jenkins": {"url": native_url, "authorization": "Basic independent-native-observer", "full_name": "team space/api", "namespace": "team space"},
                  "image": {"layout": str(directory), "image_digest": image_digest}}
        evidence_url = base + "/operations/" + request["operation_id"] + "/execution"
        responses = {evidence_url: execution, base + "/operations/" + request["operation_id"]: operation,
                     base + "/bindings?limit=100": bindings,
                     native_url + "?tree=fullName%2Cname%2C_class": {
                         "fullName": "team space/api", "name": "api", "_class": "hudson.model.FreeStyleProject"}}

        def read(url, authorization, hosts):
            document = copy.deepcopy(responses[url])
            return document, hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()

        receipt = provider_fixture_source.observe_execution(fixture.manifest, fixture.plan, config, read)
        assert receipt["outcome"] == "not-run"
        for change in ("page", "runtime", "broker", "native"):
            changed = copy.deepcopy(responses)
            if change == "native":
                changed[native_url + "?tree=fullName%2Cname%2C_class"]["name"] = "private-sibling"
            elif change == "page":
                changed[evidence_url]["pages"][0]["page"]["items"][0]["name"] = "private-sibling"
            elif change == "runtime":
                changed[evidence_url]["pages"][0]["runtime"]["executable_sha256"] = "f" * 64
            else:
                changed[evidence_url]["pages"][0]["broker"]["work"]["attempt_id"] = "foreign-attempt"
            original = responses
            responses = changed
            try:
                provider_fixture_source.observe_execution(fixture.manifest, fixture.plan, config, read)
            except ValueError:
                pass
            else:
                raise AssertionError("independent execution oracle accepted " + change)
            responses = original
        inspected = publish.inspect_execution(directory, image_digest, revision)
        assert inspected["executable_sha256"] == execution["pages"][0]["runtime"]["executable_sha256"]
        reference = fixture.manifest["criteria"]["S10-AC-01"]
        fixture.bindings["S10-AC-01"] = {"workflow": ".github/workflows/devlake-poc-provider-fixture-source.yml",
            "job": "observe", "artifact": "devlake-s10-ac01-{run_id}-{run_attempt}", "dispatch_revision": "c" * 40}

        def github(path):
            if path == "repos/aws-e/adp/actions/artifacts/" + reference["ref"]:
                return json.dumps({"workflow_run": {"id": 903, "head_sha": "c" * 40}, "expired": False,
                                   "name": "devlake-s10-ac01-903-1"}).encode()
            if path == "repos/aws-e/adp/actions/runs/903":
                return json.dumps({"id": 903, "run_attempt": 1, "head_sha": "c" * 40, "event": "workflow_dispatch",
                    "conclusion": "success", "path": ".github/workflows/devlake-poc-provider-fixture-source.yml"}).encode()
            if path == "repos/aws-e/adp/actions/runs/903/attempts/1/jobs?per_page=100":
                return json.dumps({"total_count": 1, "jobs": [{"name": "observe", "conclusion": "success", "run_id": 903,
                                                            "runner_name": "controlled-runner"}]}).encode()
            return fixture.github(path)

        for outcome in ("not-run", "pass"):
            receipt["outcome"] = outcome
            raw = json.dumps(receipt).encode()
            reference["sha256"] = hashlib.sha256(raw).hexdigest()
            fixture.by_artifact[reference["ref"]] = raw
            for phase, consumer in (("pilot", verify_campaign.pilot_document), ("closure", verify_campaign.closure_document)):
                selected = fixture.bindings if phase == "closure" else {
                    key: value for key, value in fixture.bindings.items() if not key.startswith("S08-")}
                reader = source_reader.approved_reader(fixture.manifest, fixture.plan, selected, github, phase=phase)
                try:
                    result = consumer(fixture.manifest, fixture.plan, reader)
                except ValueError:
                    assert outcome == "pass"
                else:
                    assert outcome == "not-run" and result["criteria"]["S10-AC-01"]["outcome"] == "not-run"
    finally:
        fixture.doCleanups()
