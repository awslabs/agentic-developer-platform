"""Execute V10 access/replay and compatible rollback with owned live clients."""

from __future__ import annotations

import hashlib
import os
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from tests.e2e.cli_uplift.product_onboarding_full import REGRESSION_CASES
from tests.e2e.new_ui.product_release import check_served_assets
from tests.e2e.new_ui.test_product_resume import assert_deferred_profile, installed_cli
from tests.e2e.product_onboarding.product_v02_record import private_json
from tests.e2e.product_onboarding.product_v10_attempts import (
    RELEASE_SELECTOR,
    file_reference,
    load_prior_attempts,
)
from tests.e2e.product_onboarding.product_v10_rollback import (
    ReleaseRollback,
    saved_product,
)

CLI_FILES = ("adp", "adp-onboard.py", "adp-product.py")


class ReleaseCase:
    def __init__(self, run, environment):
        self.run, self.environment = run, dict(environment)
        self.provider, self.fixture, self.record = (
            run[key] for key in ("provider", "fixture", "record")
        )
        self.directory = Path(environment["E2E_SCREENSHOT_DIR"])
        self.pass_root = Path(environment["PRODUCT_V10_PRIOR_ATTEMPTS"]).parent
        digest = hashlib.sha256(RELEASE_SELECTOR.encode()).hexdigest()[:8]
        expected = (
            self.pass_root
            / "issue-8267-ac-03"
            / ("selected-" + digest)
            / "test-results/screenshots"
        )
        if self.directory != expected or self.directory.is_symlink():
            raise ValueError(
                "V10 release evidence must remain inside its own selected suite"
            )
        self.identity = {
            "run_id": self.fixture["run_id"],
            "source_revision": self.fixture["source_revision"],
            "requirements_revision": run["requirements_revision"],
        }
        self.requests, self.snapshots, self.membership, self.results = [], [], [], {}
        self.edit, self.cleanup_result, self.observed = None, None, None
        self.rollback = ReleaseRollback(
            self.provider, environment, self.directory, read_saved=self.saved
        )
        self.artifacts = None

    def retain(self, label, value):
        path = self.directory / ("v10-" + label + "-" + uuid4().hex[:8] + ".json")
        private_json(
            path,
            {
                **self.identity,
                "suite_id": self.environment["PRODUCT_SUITE_ID"],
                "observation": value,
            },
        )
        return file_reference(self.pass_root, path)

    def saved(self):
        value = saved_product(self.provider, self.fixture)
        self.snapshots.append(
            {
                "reference": self.retain("saved", value),
                "revision": value["profile"]["revision"],
            }
        )
        return value

    def request(
        self,
        method,
        actor="owner",
        *,
        unknown=False,
        collection=False,
        body=None,
        headers=None,
    ):
        product = "no-such-product" if unknown else self.fixture["product_id"]
        path = "/api/v1/products" + (
            ""
            if collection
            else "/"
            + quote(product, safe="")
            + "/projects/"
            + quote(self.fixture["project_id"], safe="")
        )
        options = {
            "headers": {
                "Authorization": "Bearer " + self.fixture[actor]["access_token"],
                **(headers or {}),
            },
            "timeout": 30_000,
        }
        if body is not None:
            options["data"] = body
        response = getattr(self.provider.request, method)(
            self.provider.base_url + path, **options
        )
        result = {
            "status": response.status,
            "body": response.json(),
            "profile_revision": response.headers.get("profile-revision"),
        }
        self.requests.append(
            {
                "method": method,
                "actor": actor,
                "path": path,
                "body": body,
                "headers": headers or {},
                "response": deepcopy(result),
            }
        )
        return result

    def cli_show(self):
        value = installed_cli(
            self.run["binary"],
            self.run["checksums"],
            self.fixture["owner"],
            self.provider.base_url,
            [
                "show",
                "--product",
                self.fixture["product_id"],
                "--project",
                self.fixture["project_id"],
            ],
            record=self.record,
            command="product",
        )
        assert value == self.saved()["profile"], (
            "Installed CLI differs from independent saved Profile"
        )
        return value

    def prepare(self):
        # The session is created through the served UI, not invented in evidence.
        session, _ = self.run["create_ui_session"]()
        self.fixture["session_id"] = session["id"]
        selected = self.rollback.prepare(self.fixture)
        candidate = selected["candidate"]
        assert (
            candidate["cli_manifest_sha256"]
            == self.fixture["evidence_context"]["identities"]["cli_checksum"]
        )
        self.artifacts = {
            "workflow_revision": candidate["workflow_revision"],
            "schema_head": candidate["migration_head"],
            "api_image_digest": candidate["image_digest"],
            "ui_manifest_sha256": self.fixture["frontend_release"]["digest"],
            "cli_hashes": {name: self.run["checksums"][name] for name in CLI_FILES},
            "peer_state": {"context": "deferred", "l5": "deferred"},
        }
        self.artifact_ref = self.retain(
            "artifacts",
            {
                "candidate": candidate,
                "candidate_ref": selected["candidate_ref"],
                "baseline": selected["baseline"],
                "baseline_ref": selected["baseline_ref"],
                "frontend": self.fixture["frontend_release"],
                "artifacts": self.artifacts,
            },
        )

    def observe_release(self):
        ui = check_served_assets(
            self.provider.request,
            self.provider.base_url,
            self.fixture["frontend_release"],
            self.identity["source_revision"],
        )
        profile = self.cli_show()
        assert_deferred_profile(profile, self.fixture)
        runtime = self.rollback.observe(
            self.rollback.session,
            self.rollback.record["candidate"],
            True,
            self.provider.binding["internal_invoke_url"],
        )
        reference = self.retain(
            "release-readback",
            {
                "runtime": runtime,
                "served_assets": ui,
                "cli_events": self.record.cli_events,
                "profile": profile,
            },
        )
        self.observed = {
            **self.artifacts,
            "source_revision": self.identity["source_revision"],
            "workflow_revision": runtime["workflow_revision"],
            "schema_head": runtime["migration_head"],
            "api_image_digest": runtime["image_digest"],
            "artifact_ref": self.artifact_ref,
            "readback_ref": reference,
        }
        return self.observed

    def revoke(self):
        from contextlib import contextmanager

        @contextmanager
        def transition():
            membership = self.provider.membership
            before = membership.baseline()
            self.membership.append({"phase": "before", "value": before})
            try:
                membership.revoke(self.provider.state)
                observed = membership.read()
                assert observed["resource"]["membership_status"] == "revoked"
                self.membership.append({"phase": "revoked", "value": observed})
                yield
            finally:
                membership.restore(self.provider.state)
                restored = membership.baseline()
                assert membership.shape(restored) == membership.shape(before), (
                    "Release actor membership was not restored"
                )
                self.membership.append({"phase": "restored", "value": restored})

        return transition()

    def denial(self, actor):
        before = self.saved()
        with self.revoke() if actor == "revoked" else nullcontext():
            for method in ("get", "patch"):
                options = (
                    {}
                    if method == "get"
                    else {
                        "body": {"purpose": "Unauthorized update must be denied"},
                        "headers": {
                            "Idempotency-Key": uuid4().hex,
                            "If-Profile-Revision": str(before["profile"]["revision"]),
                        },
                    }
                )
                denied = self.request(method, actor, **options)
                unknown = self.request(method, actor, unknown=True, **options)
                assert denied["status"] in (403, 404) and denied == unknown, (
                    "Denied scope differs from unknown scope"
                )
        assert self.saved() == before, (
            "Denied request changed saved Product history or operations"
        )

    def stale(self):
        before = self.saved()
        revision = before["profile"]["revision"]
        body = {"purpose": "Verified release recovery edit"}
        headers = {"Idempotency-Key": uuid4().hex, "If-Profile-Revision": str(revision)}
        accepted = self.request("patch", body=body, headers=headers)
        assert accepted["status"] == 200, "Owned edit did not succeed"
        after = self.saved()
        assert after["profile"]["revision"] == revision + 1
        assert after["profile"]["product"]["purpose"] == body["purpose"]
        assert accepted["body"] == after["profile"]
        assert len(after["history"]) == len(before["history"]) + 1
        prior = {operation["id"]: operation for operation in before["operations"]}
        added = [
            operation
            for operation in after["operations"]
            if operation["id"] not in prior
        ]
        assert (
            len(added) == 1
            and added[0]["kind"] == "updateProduct"
            and added[0]["state"] == "succeeded"
        )
        assert [
            operation for operation in after["operations"] if operation["id"] in prior
        ] == before["operations"]
        self.edit = {"body": body, "headers": headers, "response": accepted}
        refused = self.request(
            "patch",
            body={"purpose": "Stale edit must not be saved"},
            headers={
                "Idempotency-Key": uuid4().hex,
                "If-Profile-Revision": str(revision),
            },
        )
        assert (
            refused["status"] == 412
            and refused["body"].get("detail", {}).get("code") == "stale_revision"
        )
        assert self.saved() == after, (
            "Stale edit changed saved values, history or receipts"
        )

    def replay(self):
        if self.edit is None:
            raise ValueError("Release replay needs the preceding accepted edit")
        before = self.saved()
        intent, manifest = self.fixture["state_store"].load(self.fixture["run_id"])
        assert (
            intent["idempotency_key"]
            == self.fixture["intent_key"]
            == manifest["idempotency_key"]
        )
        assert all(
            manifest[key] == self.fixture[key] for key in ("product_id", "project_id")
        )
        created = self.request(
            "post",
            collection=True,
            body=intent["request"],
            headers={"Idempotency-Key": intent["idempotency_key"]},
        )
        assert created["status"] in (200, 201) and created["body"] == before["profile"]
        edited = self.request(
            "patch", body=self.edit["body"], headers=self.edit["headers"]
        )
        assert edited == self.edit["response"], (
            "Replayed edit did not retain its original receipt"
        )
        assert self.saved() == before, (
            "Replay duplicated a Product, history entry or operation"
        )

    def run_regression(self, case):
        if case not in REGRESSION_CASES or case in self.results:
            raise ValueError("Unknown or repeated release regression")
        start = len(self.requests)
        if case in ("foreign_access", "revoked_access"):
            self.denial("foreign" if case == "foreign_access" else "revoked")
        else:
            (self.stale if case == "stale_revision" else self.replay)()
        artifact = self.retain(case + "-requests", self.requests[start:])
        observed = self.retain(
            case + "-readback",
            {"snapshots": self.snapshots, "membership": self.membership},
        )
        result = {
            "case_id": case,
            "run_id": self.identity["run_id"],
            "result": "pass",
            "attempt_id": self.pass_root.name + "-v10-" + case,
            "expected": "Access and replay preserve authorized saved state",
            "actual": "Actual API responses and independent saved history and receipt observations agree",
            "artifact_ref": artifact,
            "readback_ref": observed,
        }
        self.results[case] = result
        return result

    def disable_admissions(self):
        disabled = self.rollback.disable()
        saved = self.rollback.record["saved_before"]
        refused = self.request(
            "patch",
            body={"purpose": "Disabled admissions must refuse this edit"},
            headers={
                "Idempotency-Key": uuid4().hex,
                "If-Profile-Revision": str(saved["profile"]["revision"]),
            },
        )
        assert (
            refused["status"] == 503
            and refused["body"].get("detail", {}).get("code")
            == "product_profile_disabled"
        )
        assert self.saved() == saved, (
            "Disabled admission created an operation or changed saved data"
        )
        return {**disabled, "readback_ref": self.retain("admissions-denied", refused)}

    def rollback_smoke(self, disabled):
        result = self.rollback.rollback(disabled)
        stages = {entry["phase"]: entry for entry in result["observations"]}
        assert (
            set(stages) == {"quiesced", "baseline", "restored"}
            and result["restore_required"] is False
        )
        assert all(
            entry["saved"] == result["saved_before"] for entry in stages.values()
        )
        assert (
            result["candidate"]["migration_head"]
            == result["baseline"]["migration_head"]
        )
        self.cli_show()
        from tests.e2e.product_onboarding.product_v10_peer import resume_peer_session

        resumed = resume_peer_session(
            self.run["page"], self.provider, self.fixture, self.fixture["session_id"]
        )
        assert resumed == result["saved_before"]["session"], (
            "Restored UI did not resume the saved session"
        )
        check_served_assets(
            self.provider.request,
            self.provider.base_url,
            self.fixture["frontend_release"],
            self.identity["source_revision"],
        )
        screenshot = self.directory / ("v10-restored-" + uuid4().hex[:8] + ".png")
        self.run["page"].screenshot(path=str(screenshot))
        screenshot.chmod(0o600)
        return {
            "run_id": self.identity["run_id"],
            "result": "pass",
            "admissions_disabled_first": True,
            "history_retained": True,
            "receipts_retained": True,
            "schema_additive": True,
            "artifact_ref": self.artifact_ref,
            "readback_ref": self.retain(
                "rollback",
                {
                    "stages": result,
                    "cli_events": self.record.cli_events,
                    "resumed_session": resumed,
                    "screenshot": file_reference(self.pass_root, screenshot),
                },
            ),
        }

    def cleanup(self):
        if self.cleanup_result is None:
            self.rollback.restore()
            owned = self.fixture["state_store"].load(self.fixture["run_id"])[1]
            artifact_ref = self.retain("owned-retirement", owned)
            receipt = self.run["cleanup"]()
            reference = self.retain("cleanup", receipt)
            assert (
                receipt["owned_absent"] is True
                and receipt["shared_unchanged"] is True
                and receipt["status"] == "verified"
            )
            self.cleanup_result = {
                **receipt,
                "result": "pass",
                "artifact_ref": artifact_ref,
                "readback_ref": reference,
                "receipt_ref": reference,
            }
        return self.cleanup_result

    def capture_ac03_attempt(self, regressions, rollback, cleanup):
        assert set(regressions) == set(REGRESSION_CASES) == set(self.results)
        artifact = self.retain(
            "ac03-execution",
            {"requests": self.requests, "cli_events": self.record.cli_events},
        )
        readback = self.retain(
            "ac03-readback",
            {
                "regressions": regressions,
                "rollback": rollback,
                "cleanup": cleanup,
                "release": self.observed,
                "snapshots": self.snapshots,
            },
        )
        entry = {
            **self.identity,
            "scenario_id": "SCN-03",
            "selector": RELEASE_SELECTOR,
            "result": "pass",
            "expected": "All access and replay checks pass with compatible rollback and verified cleanup",
            "actual": "Executed API and CLI checks and served UI resume retained saved history through rollback and cleanup",
            "artifact_ref": artifact,
            "readback_ref": readback,
        }
        entry["attempt_history"] = [
            {
                "attempt_id": self.pass_root.name + "-v10-ac-03",
                "run_id": self.identity["run_id"],
                "result": "pass",
                "artifact_ref": artifact,
                "readback_ref": readback,
            }
        ]
        return entry

    def record_failure(self, scenario, failure):
        self.retain(
            "failure",
            {
                "scenario": scenario,
                "failure": failure,
                "requests": self.requests,
                "cli_events": self.record.cli_events,
                "rollback": self.rollback.record,
            },
        )

    def selector(self):
        return {
            **self.run,
            "artifacts": self.artifacts,
            "expected_cli_hashes": self.artifacts["cli_hashes"],
            "selected_regressions": list(REGRESSION_CASES),
            "observe_release": self.observe_release,
            "load_ac_attempts": lambda: load_prior_attempts(
                self.environment["PRODUCT_V10_PRIOR_ATTEMPTS"], self.environment
            ),
            "run_regression": self.run_regression,
            "disable_admissions": self.disable_admissions,
            "rollback_smoke": self.rollback_smoke,
            "cleanup": self.cleanup,
            "capture_ac03_attempt": self.capture_ac03_attempt,
            "record_failure": self.record_failure,
        }


def release_fixture(request):
    # Refuse missing/cross-pass evidence before creating an owned Product.
    environment = dict(os.environ)
    load_prior_attempts(environment["PRODUCT_V10_PRIOR_ATTEMPTS"], environment)
    from tests.e2e.product_onboarding.product_v10_live import journeys_fixture

    journeys = journeys_fixture(request, release=True)
    with journeys["journeys"]["idea"]() as run:
        run["fixture"].update(
            foreign=run["fixture"]["nonmember"], revoked=run["fixture"]["owner"]
        )
        release = ReleaseCase(run, environment)
        try:
            release.prepare()
            yield release.selector()
        except Exception as error:
            release.record_failure("SCN-03", type(error).__name__)
            raise
        finally:
            release.cleanup()
