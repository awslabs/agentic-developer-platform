"""Contract tests for pinned, independent acceptance inputs."""

import base64
import hashlib
import json
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[2] / "poc" / "devlake"


class RequirementsProducerTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import criterion_producers

        self.producer = criterion_producers
        self.body = "AC-01: verified source evidence"
        self.bindings = [{"issue_number": 8888, "body_sha256": hashlib.sha256(self.body.encode()).hexdigest()}]
        self.cutoff = "2026-11-01T00:00:00+00:00"
        self.issue = {"number": 8888, "state": "open", "body": self.body,
                      "repository_url": "https://api.github.com/repos/aws-e/adp"}
        self.paths = []

    def read(self, path):
        self.paths.append(path)
        return json.dumps(self.issue).encode()

    def test_independent_requirements_snapshot_never_exposes_body_or_claims_pass(self):
        result = self.producer.requirements_snapshot(self.bindings, self.cutoff, self.read)
        paths = ["repos/aws-e/adp/issues/8888"]
        self.assertEqual(self.paths, paths * 2)
        self.assertEqual(result["issue_count"], 1)
        self.assertEqual(result["scope"], "pinned-requirements-readback")
        self.assertEqual(len(result["snapshot_sha256"]), 64)
        self.assertNotIn(self.body, json.dumps(result))
        self.assertNotIn("outcome", result)

    def test_requirements_must_remain_unchanged_during_readback(self):
        for changed_read in (2,):
            self.paths.clear()

            def changing(path):
                raw = self.read(path)
                return raw + b" " if len(self.paths) == changed_read else raw

            with self.subTest(changed_read=changed_read), self.assertRaisesRegex(ValueError, "changed during readback"):
                self.producer.requirements_snapshot(self.bindings, self.cutoff, changing)
            self.assertEqual(len(self.paths), changed_read)

        self.paths.clear()

        def missing(path):
            raw = self.read(path)
            if len(self.paths) == 2:
                raise OSError("fixture source unavailable")
            return raw

        with self.assertRaisesRegex(ValueError, "confirmation is unavailable"):
            self.producer.requirements_snapshot(self.bindings, self.cutoff, missing)

    def test_changed_foreign_missing_or_unbounded_source_refuses(self):
        self.issue["body"] += " changed"
        with self.assertRaisesRegex(ValueError, "revision changed"):
            self.producer.requirements_snapshot(self.bindings, self.cutoff, self.read)
        self.issue["body"] = self.body
        for key, value in (("number", 42), ("repository_url", "https://api.github.com/repos/other/repo"),
                           ("body", None), ("pull_request", {})):
            original = self.issue.get(key)
            self.issue[key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "source differs"):
                self.producer.requirements_snapshot(self.bindings, self.cutoff, self.read)
            if original is None:
                del self.issue[key]
            else:
                self.issue[key] = original
        for bindings in ([], self.bindings * 2, [{**self.bindings[0], "body_sha256": "wrong"}]):
            with self.assertRaisesRegex(ValueError, "snapshot"):
                self.producer.requirements_snapshot(bindings, self.cutoff, self.read)
        with self.assertRaisesRegex(ValueError, "source is unavailable"):
            self.producer.requirements_snapshot(self.bindings, self.cutoff, lambda _: b"x" * (1024 * 1024 + 1))
        with self.assertRaisesRegex(ValueError, "source is unavailable"):
            self.producer.requirements_snapshot(self.bindings, self.cutoff,
                                                lambda _: (_ for _ in ()).throw(OSError("secret")))

    def test_accepted_plan_revisions_must_match_issues(self):
        node = {"issue_ref": "8888", "repository_identity": "aws-e/adp",
                "requirement_revision": self.bindings[0]["body_sha256"]}
        document = {"nodes": [node]}
        digest = self.producer.accepted_requirement_revisions(document, self.bindings)
        self.assertEqual(len(digest), 64)
        for change in ({"requirement_revision": "a" * 64}, {"repository_identity": "foreign/repo"},
                       {"issue_ref": "9999"}, {"requirement_revision": None}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "requirement revision"):
                self.producer.accepted_requirement_revisions({"nodes": [{**node, **change}]}, self.bindings)
        self.assertEqual(self.producer.accepted_requirement_revisions({"nodes": [node, node]}, self.bindings), digest)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            self.producer.accepted_requirement_revisions({"nodes": [node, {**node, "requirement_revision": "a" * 64}]},
                                                         self.bindings)
        with self.assertRaisesRegex(ValueError, "inventory"):
            self.producer.accepted_requirement_revisions({}, self.bindings)

    def test_actual_multistage_plan_requires_only_selected_consistent_revisions(self):
        source = SOURCE.parents[3] / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json"
        document = json.loads(source.read_text())
        nodes = document["nodes"]
        self.assertEqual(sum(node.get("issue_ref") == "8894" for node in nodes), 2)
        self.assertEqual(sum(node.get("issue_ref") == "8895" for node in nodes), 2)
        for node in nodes:
            if node.get("issue_ref") == "8894":
                node["requirement_revision"] = "f" * 64
        selected = [self.bindings[0], {"issue_number": 8894, "body_sha256": "f" * 64}]
        with self.assertRaisesRegex(ValueError, "revision"):
            self.producer.accepted_requirement_revisions(document, selected)
        for node in nodes:
            if node.get("issue_ref") == "8888":
                node["requirement_revision"] = self.bindings[0]["body_sha256"]
        digest = self.producer.accepted_requirement_revisions(document, selected)
        self.assertEqual(len(digest), 64)
        stages = [node for node in nodes if node.get("issue_ref") == "8894"]
        stages[1]["requirement_revision"] = "e" * 64
        with self.assertRaisesRegex(ValueError, "conflicting"):
            self.producer.accepted_requirement_revisions(document, selected)
        stages[1]["requirement_revision"] = "f" * 64
        stages[0]["repository_identity"] = "foreign/repo"
        with self.assertRaisesRegex(ValueError, "revision"):
            self.producer.accepted_requirement_revisions(document, selected)

    def test_cutoff_must_be_well_formed(self):
        for cutoff in ("2026-10-30T00:00:00Z", "2026-11-01T00:00:00"):
            if cutoff.endswith("Z"):
                self.assertEqual(self.producer.requirements_snapshot(self.bindings, cutoff, self.read)["issue_count"], 1)
            else:
                with self.assertRaisesRegex(ValueError, "cutoff"):
                    self.producer.requirements_snapshot(self.bindings, cutoff, self.read)


class HumanDecisionProducerTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import criterion_producers

        self.producer = criterion_producers
        self.start = datetime(2026, 10, 1, tzinfo=UTC)
        self.flow_id = "00000000-0000-4000-8000-000000000001"
        self.config = {"window_started_at": self.start.isoformat(),
                       "window_ended_at": (self.start + timedelta(days=2)).isoformat(),
                       "flow_id": self.flow_id, "url": "https://gateway.invalid",
                       "authorization": "Bearer PRIVATE-TOKEN", "allowed_hosts": ["gateway.invalid"]}
        self.document = {"scope": "human-decision-ledger-v1", "flow_id": self.flow_id,
                         "started_at": self.config["window_started_at"],
                         "ended_at": self.config["window_ended_at"], "complete": True,
                         "decisions": [{"id": "00000000-0000-4000-8000-000000000002",
                                        "node_id": None, "kind": "gate_approved",
                                        "created_at": self.start.isoformat()}]}

    def read(self, url, authorization, allowed_hosts):
        self.assertIn("human-decisions?started_at=", url)
        self.assertEqual(authorization, self.config["authorization"])
        self.assertEqual(allowed_hosts, self.config["allowed_hosts"])
        return self.document, "a" * 64

    def test_ledger_yields_only_measurement_without_identity_or_verdict(self):
        result = self.producer.human_decisions(self.config, self.read)
        self.assertEqual(result, {"scope": "bounded-human-decision-measurement",
                                  "decision_count": 1, "ledger_sha256": "a" * 64})
        self.assertNotIn("PRIVATE-TOKEN", json.dumps(result))

    def test_ledger_changing_between_reads_cannot_hide_later_human_decision(self):
        for changed_digest in (False, True):
            calls = []
            def changed(url, authorization, allowed_hosts):
                document, digest = self.read(url, authorization, allowed_hosts)
                calls.append(url)
                if len(calls) == 2:
                    if changed_digest:
                        return document, "b" * 64
                    return {**document, "decisions": document["decisions"] + [
                        {"id": "00000000-0000-4000-8000-000000000003", "node_id": None,
                         "kind": "gate_approved", "created_at": self.start.isoformat()}]}, digest
                return document, digest
            with self.subTest(changed_digest=changed_digest), \
                    self.assertRaisesRegex(ValueError, "ledger changed during readback"):
                self.producer.human_decisions(self.config, changed)
            self.assertEqual(len(calls), 2)

    def test_future_window_cannot_be_completed_by_source_claim(self):
        current = datetime.now(UTC)
        started = (current - timedelta(minutes=1)).isoformat()
        ended = (current + timedelta(days=1)).isoformat()
        selection = {**self.config, "window_started_at": started, "window_ended_at": ended}
        document = {**self.document, "started_at": started, "ended_at": ended, "decisions": []}
        with self.assertRaisesRegex(ValueError, "window has not ended"):
            self.producer.human_decisions(selection, lambda *_: (document, "a" * 64))


    def test_missing_truncated_foreign_replayed_or_outside_window_refuses(self):
        for key, value in (("complete", False), ("flow_id", "foreign"),
                           ("started_at", "2026-01-01T00:00:00+00:00")):
            previous = self.document[key]
            self.document[key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "ledger is missing"):
                self.producer.human_decisions(self.config, self.read)
            self.document[key] = previous
        self.document["decisions"].append(dict(self.document["decisions"][0]))
        with self.assertRaisesRegex(ValueError, "invalid decisions"):
            self.producer.human_decisions(self.config, self.read)
        self.document["decisions"].pop()
        self.document["decisions"][0]["created_at"] = self.config["window_ended_at"]
        with self.assertRaisesRegex(ValueError, "out-of-window"):
            self.producer.human_decisions(self.config, self.read)
        for invalid in ({**self.config, "window_ended_at": self.config["window_started_at"]},
                        {**self.config, "window_started_at": "2026-01-01T00:00:00+00:00"},
                        {**self.config, "window_started_at": "2026-11-01T00:00:00"}):
            with self.assertRaisesRegex(ValueError, "window is incomplete"):
                self.producer.human_decisions(invalid, self.read)


class AcceptanceInventorySnapshotTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import criterion_producers

        self.producer = criterion_producers
        self.revision = "a" * 40
        self.mapping = json.loads((SOURCE.parents[3] / criterion_producers.MAPPING_PATH).read_bytes())
        self.bindings = [{"issue_number": number, "body_sha256": "b" * 64}
                         for number in sorted({row["issue"] for row in self.mapping["criteria"]})]
        self.cutoff = "2026-11-01T00:00:00+00:00"
        self.approval = self.binding_for(hashlib.sha256(self.content()).hexdigest())
        self.source_contents = {}
        for row in self.mapping["criteria"]:
            if row["scenario_kind"] != "manual" and row["story"] != "S14":
                path, selector = row["scenario_reference"].split("::")
                self.source_contents.setdefault(path, set()).add(selector)
        self.source_contents = {path: ("\n".join(f"def {selector}(): assert True" for selector in sorted(names)) + "\n").encode()
                                for path, names in self.source_contents.items()}
        self.paths = []

    def content(self):
        return json.dumps(self.mapping, sort_keys=True).encode()

    def binding_for(self, digest):
        return {"source_revision": self.revision, "mapping_sha256": digest}

    def read(self, path):
        self.paths.append(path)
        source_path = path.split("/contents/", 1)[1].split("?ref=", 1)[0]
        content = self.content() if source_path == self.producer.MAPPING_PATH else self.source_contents[source_path]
        return json.dumps({"type": "file", "path": source_path,
                           "encoding": "base64", "content": base64.b64encode(content).decode(),
                           "sha": hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest(),
                           "size": len(content)}).encode()

    def test_accepted_git_revision_contains_exact_original_inventory(self):
        digest = hashlib.sha256(self.content()).hexdigest()
        result = self.producer.acceptance_inventory_snapshot(
            self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.assertEqual(self.paths[:1], [f"repos/aws-e/adp/contents/{self.producer.MAPPING_PATH}?ref={self.revision}"])
        self.assertEqual(set(self.paths[1:]), {f"repos/aws-e/adp/contents/{path}?ref={self.revision}"
                                                for path in self.source_contents})
        self.assertEqual((result["criterion_count"], result["pilot_criterion_count"]), (49, 46))
        self.assertEqual(result["selector_count"], 39)
        self.assertEqual(len(result["selectors_sha256"]), 64)
        self.assertEqual(result["mapping_sha256"], digest)
        self.assertEqual(result["plan_binding_sha256"], hashlib.sha256(json.dumps(
            self.approval, sort_keys=True, separators=(",", ":")).encode()).hexdigest())
        self.assertNotIn("outcome", result)

    def test_mapped_s05_selectors_exist_in_real_source_and_changed_source_refuses(self):
        path = "modules/insights/tests/devlake_poc/test_s05.py"
        source = (SOURCE.parents[3] / path).read_bytes()
        self.source_contents[path] = source
        digest = hashlib.sha256(self.content()).hexdigest()
        observed = self.producer.acceptance_inventory_snapshot(
            self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.assertEqual(observed["selector_count"], 39)
        self.source_contents[path] = source.replace(b"def test_evidence_chain():\n",
                                                    b"def test_removed_evidence_chain():\n")
        with self.assertRaisesRegex(ValueError, "selector is missing"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)

    def test_unconditional_skip_or_xfail_cannot_satisfy_pinned_selector(self):
        path = "modules/insights/tests/devlake_poc/test_s05.py"
        original = self.source_contents[path]
        selector = b"def test_evidence_chain(): assert True"
        self.assertIn(selector, original)
        digest = hashlib.sha256(self.content()).hexdigest()
        for replacement in (
            b'@pytest.mark.skip(reason="no producer")\ndef test_evidence_chain(): assert True',
            b'@pytest.mark.skipif(True, reason="no producer")\ndef test_evidence_chain(): assert True',
            b'@pytest.mark.skipif("True", reason="no producer")\ndef test_evidence_chain(): assert True',
            b'@pytest.mark.skipif(condition=True, reason="no producer")\ndef test_evidence_chain(): assert True',
            b'@pytest.mark.xfail(reason="no producer")\ndef test_evidence_chain(): assert True',
            b'def test_evidence_chain(): pytest.skip("no producer")',
            b'@pytest.mark.parametrize("case", [])\ndef test_evidence_chain(): assert True',
            b'@pytest.mark.parametrize("case", ())\ndef test_evidence_chain(): assert True',
            b'def test_evidence_chain(): pytest.xfail("no producer")',
            b'def test_evidence_chain():\n    assert True\n    pytest.skip("no producer")',
            b'def test_evidence_chain():\n    actual = 1\n    pytest.xfail("no producer")',
            b'def test_evidence_chain():\n    assert True\n    raise NotImplementedError',
            b'def test_evidence_chain():\n    if False: pytest.skip("not reached")\n    pytest.skip("no producer")',
            b'def test_evidence_chain(): return True',
            b'def test_evidence_chain(): return None',
        ):
            with self.subTest(replacement=replacement):
                self.source_contents[path] = original.replace(selector, replacement)
                with self.assertRaisesRegex(ValueError, "selector is a placeholder"):
                    self.producer.acceptance_inventory_snapshot(
                        self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.source_contents[path] = original.replace(
            selector, b'def test_evidence_chain():\n    if False: pytest.skip("not reached")\n    assert True')
        self.assertEqual(self.producer.acceptance_inventory_snapshot(
            self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)["selector_count"], 39)

    def test_mapped_s02_selectors_exist_in_real_source_and_changed_source_refuses(self):
        path = "modules/insights/tests/devlake_poc/test_s02.py"
        source = (SOURCE.parents[3] / path).read_bytes()
        self.source_contents[path] = source
        digest = hashlib.sha256(self.content()).hexdigest()
        observed = self.producer.acceptance_inventory_snapshot(
            self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.assertEqual(observed["selector_count"], 39)
        self.source_contents[path] = source.replace(b"def test_iam_renewal():\n",
                                                    b"def test_removed_iam_renewal():\n")
        with self.assertRaisesRegex(ValueError, "selector is missing"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)

    def test_mapped_s07_selectors_exist_in_real_source_and_changed_source_refuses(self):
        path = "modules/insights/tests/devlake_poc/test_s07.py"
        source = (SOURCE.parents[3] / path).read_bytes()
        self.source_contents[path] = source
        digest = hashlib.sha256(self.content()).hexdigest()
        observed = self.producer.acceptance_inventory_snapshot(
            self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.assertEqual(observed["selector_count"], 39)
        self.source_contents[path] = source.replace(b"def test_integrated_recovery():\n",
                                                    b"def test_removed_integrated_recovery():\n")
        with self.assertRaisesRegex(ValueError, "selector is missing"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)

    def test_mapped_s10_selectors_exist_in_real_source_and_missing_source_refuses(self):
        path = "tests/e2e/product_onboarding/test_devlake_connectors.py"
        source = (SOURCE.parents[3] / path).read_bytes()
        self.source_contents[path] = source
        digest = hashlib.sha256(self.content()).hexdigest()
        observed = self.producer.acceptance_inventory_snapshot(
            self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.assertEqual(observed["selector_count"], 39)
        for selector in ("provider_reuse", "credential_lifecycle", "bounded_discovery", "deployment_gate"):
            self.source_contents[path] = source.replace(f"def test_{selector}(request):\n".encode(),
                                                        f"def test_removed_{selector}(request):\n".encode())
            with self.subTest(selector=selector), self.assertRaisesRegex(ValueError, "selector is missing"):
                self.producer.acceptance_inventory_snapshot(
                    self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.source_contents[path] = source

    def test_mapped_s09_selectors_exist_in_real_source_and_changed_source_refuses(self):
        path = "modules/insights/tests/devlake_poc/test_s09.py"
        source = (SOURCE.parents[3] / path).read_bytes()
        self.source_contents[path] = source
        digest = hashlib.sha256(self.content()).hexdigest()
        observed = self.producer.acceptance_inventory_snapshot(
            self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.assertEqual(observed["selector_count"], 39)
        self.source_contents[path] = source.replace(b"def test_failed_build_retry():\n",
                                                    b"def test_removed_failed_build_retry():\n")
        with self.assertRaisesRegex(ValueError, "selector is missing"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)

    def test_mapped_s08_selector_exists_in_real_source_and_changed_source_refuses(self):
        path = "modules/insights/tests/devlake_poc/test_s08.py"
        source = (SOURCE.parents[3] / path).read_bytes()
        self.source_contents[path] = source
        digest = hashlib.sha256(self.content()).hexdigest()
        observed = self.producer.acceptance_inventory_snapshot(
            self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.assertEqual(observed["selector_count"], 39)
        self.source_contents[path] = source.replace(b"def test_cleanup_resume():\n",
                                                    b"def test_removed_cleanup_resume():\n")
        with self.assertRaisesRegex(ValueError, "selector is missing"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)

    def test_github_line_wrapped_mapping_and_scenarios_preserve_verified_bytes(self):
        digest = hashlib.sha256(self.content()).hexdigest()
        baseline = self.producer.acceptance_inventory_snapshot(
            self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        for newline in ("\n", "\r\n"):
            def wrapped(path):
                metadata = json.loads(self.read(path))
                if "/contents/" in path:
                    encoded = metadata["content"]
                    metadata["content"] = newline.join(
                        encoded[offset:offset + 60] for offset in range(0, len(encoded), 60)) + newline
                return json.dumps(metadata).encode()
            with self.subTest(newline=newline):
                result = self.producer.acceptance_inventory_snapshot(
                    self.revision, digest, self.bindings, self.approval, self.cutoff, wrapped)
                self.assertEqual(result, baseline)

    def test_wrapped_github_content_keeps_encoding_and_blob_checks(self):
        digest = hashlib.sha256(self.content()).hexdigest()
        for source in ("mapping", "scenario"):
            for invalid in ("character", "space", "type", "blob"):
                def corrupted(path):
                    metadata = json.loads(self.read(path))
                    selected = ("/contents/" in path and
                                (self.producer.MAPPING_PATH in path) == (source == "mapping"))
                    if selected:
                        metadata["content"] += "\n"
                        if invalid == "blob":
                            metadata["sha"] = "0" * 40
                        elif invalid == "type":
                            metadata["content"] = 1
                        else:
                            metadata["content"] += "!" if invalid == "character" else " "
                    return json.dumps(metadata).encode()
                with self.subTest(source=source, invalid=invalid), self.assertRaisesRegex(
                        ValueError, "source is unavailable"):
                    self.producer.acceptance_inventory_snapshot(
                        self.revision, digest, self.bindings, self.approval, self.cutoff, corrupted)

    def test_changed_foreign_missing_and_unbounded_inventory_refuses(self):
        digest = hashlib.sha256(self.content()).hexdigest()
        with self.assertRaisesRegex(ValueError, "revision changed"):
            self.producer.acceptance_inventory_snapshot(self.revision, "0" * 64, self.bindings,
                                                        self.binding_for("0" * 64), self.cutoff, self.read)
        for invalid in ("HEAD", "b" * 39, "b" * 41):
            with self.subTest(revision=invalid), self.assertRaisesRegex(ValueError, "pins are incomplete"):
                self.producer.acceptance_inventory_snapshot(invalid, digest, self.bindings,
                                                            self.approval, self.cutoff, self.read)
        with self.assertRaisesRegex(ValueError, "issue bindings differ"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, digest, [{"issue_number": 42, "body_sha256": "b" * 64}],
                self.approval, self.cutoff, self.read)
        with self.assertRaisesRegex(ValueError, "issue bindings differ"):
            self.producer.acceptance_inventory_snapshot(self.revision, digest, self.bindings[:-1],
                                                        self.approval, self.cutoff, self.read)
        previous = self.mapping["criteria"][0]["scenario_id"]
        self.mapping["criteria"][0]["scenario_id"] = "SCN-99"
        with self.assertRaisesRegex(ValueError, "inventory is incomplete"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, hashlib.sha256(self.content()).hexdigest(), self.bindings,
                self.binding_for(hashlib.sha256(self.content()).hexdigest()), self.cutoff, self.read)
        self.mapping["criteria"][0]["scenario_id"] = previous
        with self.assertRaisesRegex(ValueError, "source is unavailable"):
            self.producer.acceptance_inventory_snapshot(self.revision, digest, self.bindings,
                                                        self.approval, self.cutoff,
                                                        lambda _: b"x" * (1024 * 1024 + 1))
        def foreign(path):
            metadata = json.loads(self.read(path))
            metadata["sha"] = "0" * 40
            return json.dumps(metadata).encode()
        with self.assertRaisesRegex(ValueError, "source is unavailable"):
            self.producer.acceptance_inventory_snapshot(self.revision, digest, self.bindings,
                                                        self.approval, self.cutoff, foreign)

    def test_missing_changed_or_unpinned_scenario_source_refuses(self):
        digest = hashlib.sha256(self.content()).hexdigest()
        path, selector = self.mapping["criteria"][10]["scenario_reference"].split("::")
        previous = self.source_contents[path]
        self.source_contents[path] = previous.replace(f"def {selector}(): assert True\n".encode(), b"")
        with self.assertRaisesRegex(ValueError, "selector is missing"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.source_contents[path] = b"def test_invalid(: pass"
        with self.assertRaisesRegex(ValueError, "source is unavailable"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.source_contents[path] = previous
        with self.assertRaisesRegex(ValueError, "source is unavailable"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, digest, self.bindings, self.approval, self.cutoff,
                lambda path: (_ for _ in ()).throw(OSError("private source"))
                if "/contents/" in path and self.producer.MAPPING_PATH not in path else self.read(path))

        for body in ("pass", "...", "raise NotImplementedError", "\"placeholder\"; pass"):
            self.source_contents[path] = previous.replace(
                f"def {selector}(): assert True\n".encode(), f"def {selector}(): {body}\n".encode())
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, "selector is a placeholder"):
                self.producer.acceptance_inventory_snapshot(
                    self.revision, digest, self.bindings, self.approval, self.cutoff, self.read)
        self.source_contents[path] = previous
        previous_ref = self.mapping["criteria"][10]["scenario_reference"]
        self.mapping["criteria"][10]["scenario_reference"] = "../../foreign.py::test_foreign"
        changed_digest = hashlib.sha256(self.content()).hexdigest()
        with self.assertRaisesRegex(ValueError, "selector is missing"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, changed_digest, self.bindings,
                self.binding_for(changed_digest), self.cutoff, self.read)
        self.mapping["criteria"][10]["scenario_reference"] = previous_ref

    def test_missing_foreign_or_changed_plan_binding_refuses(self):
        digest = hashlib.sha256(self.content()).hexdigest()
        for approval in (None, {**self.approval, "source_revision": "b" * 40},
                         {**self.approval, "mapping_sha256": "0" * 64},
                         {**self.approval, "user_id": 42}):
            with self.subTest(plan_binding=approval), self.assertRaisesRegex(ValueError, "plan binding differs"):
                self.producer.acceptance_inventory_snapshot(
                    self.revision, digest, self.bindings, approval, self.cutoff, self.read)
        with self.assertRaisesRegex(ValueError, "cutoff is incomplete"):
            self.producer.acceptance_inventory_snapshot(
                self.revision, digest, self.bindings, self.approval, "2026-11-01", self.read)
