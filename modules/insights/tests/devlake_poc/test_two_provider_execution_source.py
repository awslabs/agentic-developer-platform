"""Two independently authorized execution observations with isolated read transports."""

import asyncio
import copy
import hashlib
import importlib.util
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from modules.insights.tests.devlake_poc import test_closure_campaign, test_s07

SOURCE = Path(__file__).resolve().parents[2] / "poc/devlake"


class TwoProviderExecutionSourceTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import provider_fixture_source
        import source_reader
        import verify_campaign

        self.reader = source_reader
        self.consumer = verify_campaign
        self.producer = provider_fixture_source
        self.fixture = test_closure_campaign.ClosureReceiptTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        manifest = self.fixture.manifest
        manifest["component_digests"]["connector"] = "e" * 64
        for phase in ("pilot", "s08"):
            manifest[phase]["component_digests"] = manifest["component_digests"]
        pins = self.consumer._pilot_pins(manifest)
        for reference in manifest["criteria"].values():
            document = json.loads(self.fixture.by_artifact[reference["ref"]])
            document.update(pins)
            raw = json.dumps(document).encode()
            self.fixture.by_artifact[reference["ref"]] = raw
            reference["sha256"] = hashlib.sha256(raw).hexdigest()
        self.inspected = {"image_digest": "sha256:" + "e" * 64,
                          "customization_commit": manifest["source_revision"],
                          "source_manifest_sha256": "f" * 64, "executable_sha256": "a" * 64}
        base = "https://gateway.example.test/v1/products/product-fixture/projects/project-fixture"
        self.config = {"source_revision": manifest["source_revision"],
                       "allowed_hosts": ["gateway.example.test", "jenkins.example.test", "argocd.example.test"],
                       "image": {"layout": "/tmp/controlled-oci-layout", "image_digest": self.inspected["image_digest"]},
                       "connections": []}
        self.responses = {}
        for provider, name, namespace, native, url in (
            ("jenkins", "team space/api", "team space",
             {"fullName": "team space/api", "name": "api", "_class": "hudson.model.FreeStyleProject"},
             "https://jenkins.example.test/jenkins/job/team%20space/job/api/api/json"),
            ("argocd", "api", "team/ns",
             {"metadata": {"name": "api", "namespace": "ns"}, "spec": {"project": "team"}},
             "https://argocd.example.test/api/v1/applications/api?project=team&appNamespace=ns"),
        ):
            gateway = {"tenant_id": "tenant-fixture", "product_id": "product-fixture",
                       "project_id": "project-fixture", "operation_id": provider + "-operation",
                       "binding_id": provider + "-binding", "profile_url": base,
                       "authorization": "Bearer independent-observer"}
            native_config = {"url": url, "authorization": "Bearer native-" + provider,
                             "namespace": namespace, "full_name" if provider == "jenkins" else "name": name}
            self.config["connections"].append({"gateway": gateway, provider: native_config})
            request = {key: gateway[key] for key in ("tenant_id", "product_id", "project_id", "operation_id", "binding_id")}
            request.update(provider=provider, attempt_id=provider + "-attempt", cursor="", limit=100)
            work = {**request, "connection_id": provider + "-connection", "binding_generation": 1,
                    "installation": False, "namespace": namespace}
            kind = "ci_job" if provider == "jenkins" else "deployment_application"
            fields = [kind, namespace, name, "api"]
            if provider == "jenkins":
                fields.append(name)
            resource = {"kind": kind, "namespace": namespace, "native_id": name, "name": "api",
                        "provenance": "observation_only", "source_revision": "observation-sha256:" +
                        hashlib.sha256("\0".join(fields).encode()).hexdigest()}
            if provider == "jenkins":
                resource["full_name"] = name
            envelope = {"jobs" if provider == "jenkins" else "items": [native]}
            canonical = lambda document: json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
            evidence = {"schema_version": "profile-discovery-execution/1", **{key: gateway[key] for key in
                        ("tenant_id", "product_id", "project_id", "operation_id")},
                        "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                        "pages": [{"runtime": {"request": request, "provider_function":
                                   f"github.com/apache/devlake/plugins/{provider}/api.ADPListRemoteScopes",
                                   "customization_commit": self.inspected["customization_commit"],
                                   "source_manifest_sha256": self.inspected["source_manifest_sha256"],
                                   "executable_sha256": self.inspected["executable_sha256"]},
                                   "broker": {"work": work, "action": "jenkins.job.read" if provider == "jenkins"
                                              else "argocd.application.read",
                                              "response_sha256": hashlib.sha256(canonical(envelope)).hexdigest()},
                                   "page": {"contract_version": 1, "coverage": "complete", "next_cursor": "",
                                            "items": [resource]}}]}
            operation = {"id": gateway["operation_id"], "kind": "discoverSources", "state": "succeeded",
                         "coverage": "complete", "cursor": None, "resources": [{**resource,
                         "binding_id": gateway["binding_id"]}], **{key: gateway[key] for key in
                         ("tenant_id", "product_id", "project_id")}}
            bindings = {"next_cursor": None, "items": [{"id": gateway["binding_id"], "status": "healthy",
                        "project_id": gateway["project_id"], "generation": 1, "selection": {"provider": provider,
                        "kind": kind, "namespace": namespace, "native_id": name,
                        "connection_ref": {"kind": "credential", "id": work["connection_id"]}}}]}
            self.responses[base + "/operations/" + gateway["operation_id"] + "/execution"] = evidence
            self.responses[base + "/operations/" + gateway["operation_id"]] = operation
            self.responses.setdefault(base + "/bindings?limit=100", {"next_cursor": None, "items": []})["items"].extend(bindings["items"])
            self.responses[url + ("?tree=fullName%2Cname%2C_class" if provider == "jenkins" else "")] = native

    def read(self, url, authorization, hosts):
        document = copy.deepcopy(self.responses[url])
        return document, hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()

    def test_producer_retains_two_distinct_executions_without_claiming_live_pass(self):
        receipt = self.producer.observe_execution(
            self.fixture.manifest, self.fixture.plan, self.config, self.read,
            lambda *_: self.inspected)
        self.assertEqual(receipt["outcome"], "not-run")
        measured = receipt["observations"]["discovery_execution"]
        self.assertEqual(set(measured["observations"]), {"jenkins", "argocd"})
        for provider in ("jenkins", "argocd"):
            self.assertEqual(measured["observations"][provider]["image"], self.inspected)
        self.assertNotEqual(measured["observations"]["jenkins"]["identity_sha256"]["connection_id"],
                            measured["observations"]["argocd"]["identity_sha256"]["connection_id"])
        self.assertNotIn("jenkins-connection", json.dumps(receipt))
        self.assertNotIn("argocd-connection", json.dumps(receipt))

    def consume_artifact(self, receipt):
        reference = self.fixture.manifest["criteria"]["S10-AC-01"]
        raw = json.dumps(receipt, sort_keys=True).encode()
        reference["sha256"] = hashlib.sha256(raw).hexdigest()
        self.fixture.by_artifact[reference["ref"]] = raw
        workflow = ".github/workflows/devlake-poc-provider-fixture-source.yml"
        self.fixture.bindings["S10-AC-01"] = {
            "workflow": workflow, "job": "observe", "dispatch_revision": "c" * 40,
            "artifact": "devlake-s10-ac01-{run_id}-{run_attempt}"}
        prefix = "repos/aws-e/adp/actions/"

        def github(path):
            if path == prefix + "artifacts/" + reference["ref"]:
                return json.dumps({"workflow_run": {"id": 903, "head_sha": "c" * 40}, "expired": False,
                                   "name": "devlake-s10-ac01-903-1"}).encode()
            if path == prefix + "runs/903":
                return json.dumps({"id": 903, "run_attempt": 1, "head_sha": "c" * 40,
                                   "event": "workflow_dispatch", "conclusion": "success", "path": workflow}).encode()
            if path == prefix + "runs/903/attempts/1/jobs?per_page=100":
                return json.dumps({"total_count": 1, "jobs": [{"name": "observe", "conclusion": "success",
                                  "run_id": 903, "runner_name": "controlled-runner"}]}).encode()
            return self.fixture.github(path)

        results = []
        for phase, consumer in (("pilot", self.consumer.pilot_document),
                                ("closure", self.consumer.closure_document)):
            bindings = self.fixture.bindings if phase == "closure" else {
                key: value for key, value in self.fixture.bindings.items() if not key.startswith("S08-")}
            reader = self.reader.approved_reader(self.fixture.manifest, self.fixture.plan, bindings,
                                                 github, phase=phase)
            results.append((consumer, reader))
        return results

    def consume_execution(self):
        receipt = self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                                  self.config, self.read, lambda *_: self.inspected)
        return [consumer(self.fixture.manifest, self.fixture.plan, reader)
                for consumer, reader in self.consume_artifact(receipt)]

    def test_protected_artifact_reaches_both_consumers_without_live_pass(self):
        receipt = self.producer.observe_execution(
            self.fixture.manifest, self.fixture.plan, self.config, self.read,
            lambda *_: self.inspected)
        self.assertEqual(receipt["observer"], "independent-two-provider-execution-source")
        for consumer, reader in self.consume_artifact(receipt):
            result = consumer(self.fixture.manifest, self.fixture.plan, reader)
            self.assertEqual(result["criteria"]["S10-AC-01"]["outcome"], "not-run")
            self.assertNotEqual(result["status"], "pass")

    def test_gateway_broker_wire_shape_reaches_both_consumers(self):
        if importlib.util.find_spec("src") is None:
            self.skipTest("requires Gateway test dependencies and modules/gateway on PYTHONPATH")
        from src.internal import profile_discovery_authority as authority
        from src.product_onboarding import expanded_provider
        from src.products.models import ProductOperation, ProductSourceBinding
        from src.shared.models.vault import UserCredential

        gateway = self.config["connections"][1]["gateway"]
        evidence_url = gateway["profile_url"] + "/operations/" + gateway["operation_id"] + "/execution"
        page = self.responses[evidence_url]["pages"][0]
        body = authority.ResolveProfileWork.model_validate({
            key: value for key, value in page["runtime"]["request"].items() if key != "provider"})
        credential = UserCredential(id="argocd-connection", org_id=body.tenant_id, user_id="actor",
                                    service="argocd", credential_type="bearer", secret_arn="fixture-only")
        binding = ProductSourceBinding(
            id=body.binding_id, tenant_id=body.tenant_id, project_id=body.project_id,
            provider="argocd", kind="deployment_application", namespace="team/ns", native_id="api",
            credential_id=credential.id, generation=1, status="healthy",
            observed={"source_revision": "observed-revision", "credential_version": "fixture-version"})
        revision = hashlib.sha256(json.dumps([str(value) for value in authority.connection_fence(credential)],
                                            separators=(",", ":")).encode()).hexdigest()
        expiry = datetime.now(timezone.utc) + timedelta(hours=1)
        operation = ProductOperation(
            id=body.operation_id, tenant_id=body.tenant_id, product_id=body.product_id,
            project_id=body.project_id, actor_id="actor", session_id="session", operation="discoverSources",
            state="running", lease_owner=body.attempt_id, attempt_count=1, lease_until=expiry, expires_at=expiry,
            request={"adapter": "devlake", "consumer": "connector", "binding_ids": [binding.id],
                     "generations": [1], "connection_fences": [revision],
                     "source_revisions": [binding.observed["source_revision"]]},
            receipt={"index": 0, "page": 1})
        records = {ProductOperation: operation, ProductSourceBinding: binding, UserCredential: credential}
        database = Mock(get=AsyncMock(side_effect=lambda model, *_args, **_kwargs: records[model]),
                        commit=AsyncMock(), rollback=AsyncMock())
        service = Mock(agent_registry_id="connector")
        native = self.responses[self.config["connections"][1]["argocd"]["url"]]
        native_read = AsyncMock(return_value=({"items": [native]}, {}, "fixture-version"))
        with patch.object(authority, "service_actor", return_value=service), \
                patch.object(authority, "service_tenant", return_value=body.tenant_id), \
                patch.object(authority, "connector_enabled", AsyncMock(return_value=True)), \
                patch.object(authority, "scoped_session", AsyncMock(return_value=(
                    SimpleNamespace(id="actor"), SimpleNamespace(archived_at=None), None, None))), \
                patch.object(authority, "collection_connection_access", AsyncMock(return_value=credential)), \
                patch.object(authority, "binding_view", return_value={"status": "healthy"}), \
                patch("src.auth.vault_routes.get_secrets_manager", return_value=Mock()), \
                patch.object(expanded_provider, "read", native_read):
            for namespace in ("team/ns", "other/ns", "team/other"):
                with self.subTest(namespace=namespace):
                    binding.namespace = namespace
                    method, path, query, payload = expanded_provider.expected("argocd", namespace, "", 100)
                    request = authority.ProviderPageWork(**body.model_dump(), method=method,
                                                         path=path, query=query, body=payload)
                    result = asyncio.run(authority.read_profile_provider_page(request, Mock(), database))
                    self.assertEqual(result["work"]["namespace"], namespace)
                    recorded = operation.receipt["broker_observation"]
                    self.assertEqual(recorded["work"], result["work"])
                    page["broker"] = json.loads(json.dumps(recorded))
                    if namespace != "team/ns":
                        with self.assertRaisesRegex(ValueError, "execution source authority"):
                            self.consume_execution()
                        continue
                    for consumed in self.consume_execution():
                        self.assertEqual(consumed["criteria"]["S10-AC-01"]["outcome"], "not-run")
                        self.assertNotEqual(consumed["status"], "pass")

    def test_argocd_broker_requires_full_selected_project_and_namespace(self):
        gateway = self.config["connections"][1]["gateway"]
        evidence = self.responses[gateway["profile_url"] + "/operations/" + gateway["operation_id"] + "/execution"]
        for namespace in ("team", "other/ns", "team/other"):
            with self.subTest(namespace=namespace):
                evidence["pages"][0]["broker"]["work"]["namespace"] = namespace
                with self.assertRaisesRegex(ValueError, "execution source authority"):
                    self.consume_execution()

    def test_argocd_native_project_or_namespace_mismatch_stops_artifact_pipeline(self):
        native = self.responses[self.config["connections"][1]["argocd"]["url"]]
        for section, field in (("spec", "project"), ("metadata", "namespace")):
            with self.subTest(field=field):
                original = native[section][field]
                native[section][field] = "other"
                with self.assertRaisesRegex(ValueError, "native job"):
                    self.consume_execution()
                native[section][field] = original

    def test_wrong_provider_in_go_page_is_refused(self):
        connection = self.config["connections"][1]["gateway"]
        evidence = self.responses[connection["profile_url"] + "/operations/" +
                                  connection["operation_id"] + "/execution"]
        evidence["pages"][0]["page"]["items"][0]["provider"] = "jenkins"
        with self.assertRaisesRegex(ValueError, "Go page"):
            self.producer.observe_execution(self.fixture.manifest, self.fixture.plan, self.config,
                                            self.read, lambda *_: self.inspected)

    def test_duplicated_connection_ref_is_refused_after_readback(self):
        connection = self.config["connections"][1]["gateway"]
        base = connection["profile_url"]
        evidence = self.responses[base + "/operations/" + connection["operation_id"] + "/execution"]
        evidence["pages"][0]["broker"]["work"]["connection_id"] = "jenkins-connection"
        binding = next(item for item in self.responses[base + "/bindings?limit=100"]["items"]
                       if item["id"] == connection["binding_id"])
        binding["selection"]["connection_ref"]["id"] = "jenkins-connection"
        with self.assertRaisesRegex(ValueError, "independent"):
            self.producer.observe_execution(self.fixture.manifest, self.fixture.plan, self.config,
                                            self.read, lambda *_: self.inspected)

    def test_mislabeled_or_duplicated_artifact_is_refused_by_both_consumers(self):
        receipt = self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                                  self.config, self.read, lambda *_: self.inspected)
        for change in (lambda proof: proof["argocd"].update(provider_function=proof["jenkins"]["provider_function"]),
                       lambda proof: proof["argocd"]["identity_sha256"].update(
                           connection_id=proof["jenkins"]["identity_sha256"]["connection_id"])):
            wrong = copy.deepcopy(receipt)
            change(wrong["observations"]["discovery_execution"]["observations"])
            for consumer, reader in self.consume_artifact(wrong):
                with self.assertRaises(ValueError):
                    consumer(self.fixture.manifest, self.fixture.plan, reader)

    def test_changed_provider_bindings_and_native_namespace_are_refused(self):
        for provider in ("jenkins", "argocd"):
            gateway = self.config["connections"][("jenkins", "argocd").index(provider)]["gateway"]
            base = gateway["profile_url"]
            bindings = self.responses[base + "/bindings?limit=100"]["items"]
            binding = next(item for item in bindings if item["id"] == gateway["binding_id"])
            original = binding["selection"]["namespace"]
            with self.subTest(provider=provider, mismatch="binding"):
                binding["selection"]["namespace"] = "wrong/namespace"
                with self.assertRaisesRegex(ValueError, "selected image|selected"):
                    self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                                    self.config, self.read, lambda *_: self.inspected)
                binding["selection"]["namespace"] = original
            with self.subTest(provider=provider, mismatch="go-and-operation"):
                operation_url = base + "/operations/" + gateway["operation_id"]
                evidence = self.responses[operation_url + "/execution"]
                operation = self.responses[operation_url]
                evidence["pages"][0]["page"]["items"][0]["namespace"] = "wrong/namespace"
                operation["resources"][0]["namespace"] = "wrong/namespace"
                with self.assertRaisesRegex(ValueError, "Go page"):
                    self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                                    self.config, self.read, lambda *_: self.inspected)
                evidence["pages"][0]["page"]["items"][0]["namespace"] = original
                operation["resources"][0]["namespace"] = original

    def test_incorrect_native_fields_are_refused_for_both_providers(self):
        for provider in ("jenkins", "argocd"):
            with self.subTest(provider=provider):
                connection = self.config["connections"][("jenkins", "argocd").index(provider)]
                gateway = connection["gateway"]
                native = connection[provider]
                native_url = native["url"] + ("?tree=fullName%2Cname%2C_class" if provider == "jenkins" else "")
                document = self.responses[native_url]
                if provider == "jenkins":
                    document["_class"] = "not-a-jenkins-job"
                else:
                    document["metadata"]["namespace"] = "elsewhere"
                with self.assertRaisesRegex(ValueError, "native job"):
                    self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                                    self.config, self.read, lambda *_: self.inspected)
                if provider == "jenkins":
                    document["_class"] = "hudson.model.FreeStyleProject"
                else:
                    document["metadata"]["namespace"] = "ns"

    def test_changed_artifact_binding_and_invalid_native_digest_are_refused_by_both_consumers(self):
        receipt = self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                                  self.config, self.read, lambda *_: self.inspected)
        readers = self.consume_artifact(receipt)
        self.fixture.bindings["S10-AC-01"]["artifact"] = "devlake-s01-ac02-{run_id}-{run_attempt}"
        for consumer, reader in readers:
            with self.assertRaises(ValueError):
                consumer(self.fixture.manifest, self.fixture.plan, reader)
        self.fixture.bindings["S10-AC-01"]["artifact"] = "devlake-s10-ac01-{run_id}-{run_attempt}"
        wrong = copy.deepcopy(receipt)
        wrong["observations"]["discovery_execution"]["observations"]["argocd"]["native_sha256"] = "not-a-digest"
        for consumer, reader in self.consume_artifact(wrong):
            with self.assertRaises(ValueError):
                consumer(self.fixture.manifest, self.fixture.plan, reader)

    def test_unmeasured_artifact_claim_is_refused_by_both_consumers(self):
        receipt = self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                                  self.config, self.read, lambda *_: self.inspected)
        receipt["second_provider_outcome"] = "pass"
        for consumer, reader in self.consume_artifact(receipt):
            with self.assertRaises(ValueError):
                consumer(self.fixture.manifest, self.fixture.plan, reader)

    def test_wrong_executable_is_refused_by_producer_and_both_consumers(self):
        for provider in ("jenkins", "argocd"):
            with self.subTest(provider=provider):
                connection = self.config["connections"][("jenkins", "argocd").index(provider)]["gateway"]
                evidence = self.responses[connection["profile_url"] + "/operations/" +
                                          connection["operation_id"] + "/execution"]
                runtime = evidence["pages"][0]["runtime"]
                runtime["executable_sha256"] = "b" * 64
                with self.assertRaisesRegex(ValueError, "selected image"):
                    self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                                    self.config, self.read, lambda *_: self.inspected)
                runtime["executable_sha256"] = self.inspected["executable_sha256"]
        receipt = self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                                  self.config, self.read, lambda *_: self.inspected)
        wrong = copy.deepcopy(receipt)
        argocd = wrong["observations"]["discovery_execution"]["observations"]["argocd"]
        argocd["image"] = {**argocd["image"], "executable_sha256": "b" * 64}
        for consumer, reader in self.consume_artifact(wrong):
            with self.assertRaisesRegex(ValueError, "duplicates|image"):
                consumer(self.fixture.manifest, self.fixture.plan, reader)

    def test_stopped_go_cannot_publish_or_be_forged_into_acceptance(self):
        def stopped(url, authorization, hosts):
            if url.endswith("/execution"):
                raise ConnectionError("Go execution unavailable")
            return self.read(url, authorization, hosts)

        with self.assertRaisesRegex(ConnectionError, "Go execution unavailable"):
            self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                            self.config, stopped, lambda *_: self.inspected)
        receipt = self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                                  self.config, self.read, lambda *_: self.inspected)
        receipt["outcome"] = "pass"
        for consumer, reader in self.consume_artifact(receipt):
            with self.assertRaises(ValueError):
                consumer(self.fixture.manifest, self.fixture.plan, reader)

    def test_source_definition_and_dispatch_revisions_cannot_replace_each_other(self):
        receipt = self.producer.observe_execution(self.fixture.manifest, self.fixture.plan,
                                                  self.config, self.read, lambda *_: self.inspected)
        self.assertEqual(receipt["source_revision"], self.fixture.manifest["source_revision"])
        self.assertEqual(receipt["definition_revision"], self.fixture.manifest["definition_revision"])
        for field in ("source_revision", "definition_revision"):
            wrong = copy.deepcopy(receipt)
            wrong[field] = "d" * 40
            for consumer, reader in self.consume_artifact(wrong):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    consumer(self.fixture.manifest, self.fixture.plan, reader)
        readers = self.consume_artifact(receipt)
        self.fixture.bindings["S10-AC-01"]["dispatch_revision"] = "d" * 40
        for consumer, reader in readers:
            with self.assertRaises(ValueError):
                consumer(self.fixture.manifest, self.fixture.plan, reader)

    def test_workflow_dispatches_and_names_only_the_selected_criterion(self):
        workflow = (SOURCE.parents[3] / ".github/workflows/devlake-poc-provider-fixture-source.yml").read_text()
        self.assertIn('type: choice', workflow)
        self.assertIn('--criterion-id "$CRITERION_ID"', workflow)
        self.assertIn("if: inputs.criterion_id == 'S10-AC-01'", workflow)
        self.assertIn('name: devlake-s10-ac01-${{ github.run_id }}-${{ github.run_attempt }}', workflow)
        self.assertIn("if: inputs.criterion_id == 'S01-AC-02'", workflow)


class SevenProviderProfileCriterionTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import provider_fixture_source
        import source_reader
        import verify_campaign

        self.producer = provider_fixture_source
        self.reader = source_reader
        self.consumer = verify_campaign
        self.provider = test_s07.ProviderProfileSourceTests()
        self.provider.setUp()
        self.addCleanup(self.provider.doCleanups)
        self.selection = self.provider.expanded()
        config, responses, _, _ = self.provider.shared_jira_fixture()
        self.provider.responses = responses
        self.config = config
        self.fixture = test_closure_campaign.ClosureReceiptTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.manifest["provider_selection"] = self.selection

    def test_seven_typed_provider_sources_reach_both_consumers(self):
        receipt = self.producer.observe_profile(
            self.fixture.manifest, self.fixture.plan, self.config, self.provider.read)
        self.assertEqual(receipt["outcome"], "pass")
        self.assertEqual(set(receipt["observations"]["provider_profile"]["observations"]),
                         set(self.selection["providers"]) | {"github", "jira", "profile"})
        reference = self.fixture.manifest["criteria"]["S14-AC-01"]
        raw = json.dumps(receipt, sort_keys=True).encode()
        reference["sha256"] = hashlib.sha256(raw).hexdigest()
        self.fixture.by_artifact[reference["ref"]] = raw
        workflow = ".github/workflows/devlake-poc-provider-fixture-source.yml"
        self.fixture.bindings["S14-AC-01"] = {"workflow": workflow, "job": "observe",
            "artifact": "devlake-s14-ac01-{run_id}-{run_attempt}", "dispatch_revision": "c" * 40}
        prefix = "repos/aws-e/adp/actions/"

        def github(path):
            if path == prefix + "artifacts/" + reference["ref"]:
                return json.dumps({"workflow_run": {"id": 903, "head_sha": "c" * 40}, "expired": False,
                                   "name": "devlake-s14-ac01-903-1"}).encode()
            if path == prefix + "runs/903":
                return json.dumps({"id": 903, "run_attempt": 1, "head_sha": "c" * 40,
                                   "event": "workflow_dispatch", "conclusion": "success", "path": workflow}).encode()
            if path == prefix + "runs/903/attempts/1/jobs?per_page=100":
                return json.dumps({"total_count": 1, "jobs": [{"name": "observe", "conclusion": "success",
                                  "run_id": 903, "runner_name": "controlled-runner"}]}).encode()
            return self.fixture.github(path)

        for phase, consumer in (("pilot", self.consumer.pilot_document),
                                ("closure", self.consumer.closure_document)):
            bindings = self.fixture.bindings if phase == "closure" else {
                key: value for key, value in self.fixture.bindings.items() if not key.startswith("S08-")}
            reader = self.reader.approved_reader(self.fixture.manifest, self.fixture.plan, bindings,
                                                 github, phase=phase)
            result = consumer(self.fixture.manifest, self.fixture.plan, reader)
            self.assertEqual(result["criteria"]["S14-AC-01"]["outcome"], "pass")
            self.assertNotEqual(result["status"], "pass")
            self.assertEqual(result["criteria"]["S14-AC-02"]["outcome"], "not-run")
        self.assertNotIn("private", json.dumps(receipt))

    def test_workflow_selects_s14_artifact_with_protected_provider_selection(self):
        workflow = (SOURCE.parents[3] / ".github/workflows/devlake-poc-provider-fixture-source.yml").read_text()
        self.assertIn("ADP_DEVLAKE_PROVIDER_SELECTION: ${{ secrets.ADP_DEVLAKE_PROVIDER_SELECTION }}", workflow)
        self.assertIn("if: inputs.criterion_id == 'S14-AC-01'", workflow)
        self.assertIn('name: devlake-s14-ac01-${{ github.run_id }}-${{ github.run_attempt }}', workflow)
