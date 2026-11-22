"""Exercise the composed dev migration gate without external mutations."""

import contextlib
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from installation import automatic_release
from installation.config import Refusal
from installation.release_fence import ReleaseFence
from installation.runner import Installer
from . import test_release_fence, test_scoped_release


ROOT = Path(__file__).resolve().parents[5]
WORKFLOW = ROOT / ".github/workflows/superplane-k8s-deploy.yml"
SOURCE = "a" * 40
SHA256 = "b" * 64
BACKUP = {
    "identifier": "fixture-snapshot",
    "source_identifier": "fixture-database",
    "source_resource_id": "fixture-resource",
    "created_at": "2026-01-01T00:00:00+00:00",
}


@pytest.fixture
def release_inputs(tmp_path, monkeypatch):
    directory = tmp_path / "artifact"
    directory.mkdir()
    (directory / "delivery-receipt.json").write_text(
        json.dumps({"source_revision": SOURCE})
    )
    environment_path = tmp_path / "environment.yaml"
    environment_path.write_text(
        "environment: dev\nnamespace: superplane\ndatabase:\n  schema: superplane\n  database: superplane-db\n"
    )
    preflight = tmp_path / "preflight.json"
    preflight.write_text(
        json.dumps(
            {
                "source_revision": SOURCE,
                "lock_sha256": SHA256,
                "applicable": ["superplane"],
                "backup_evidence": BACKUP,
            }
        )
    )
    effects = []
    observed_backup = dict(BACKUP)

    def prepare(*args, **kwargs):
        effects.append("check-artifact-role-backup")
        return {"backup_evidence": observed_backup}

    class Installer:
        def __init__(self, environment, lock, output):
            assert environment["environment"] == "dev"
            assert lock["source_revision"] == SOURCE
            self.env = environment
            self.lock = lock
            self.receipt = {}

        def preflight(self):
            effects.append("check-target")

        def verify_deployment_identity(self):
            pass

        @contextlib.contextmanager
        def exclusive(self):
            effects.append("acquire-lock")
            try:
                yield
            except BaseException:
                effects.append("retain-lock")
                raise
            else:
                effects.append("release-lock")

        def begin_promotion(self, selected):
            effects.append("claim")
            assert "domain" in selected

        def phase(self, name, action, **kwargs):
            effects.append(name)
            action()

        def kube(self, *args):
            effects.append("read-live-schema")
            assert args[:2] == ("exec", "deployment/superplane-api")
            return SimpleNamespace(
                stdout=json.dumps(
                    {
                        "revision": "fixture-head",
                        "schema": "superplane",
                        "database": "superplane-db",
                    }
                )
            )

        def json(self, response):
            return json.loads(response.stdout)

        def save(self):
            pass

        def scoped_release(self, selected, token):
            effects.append("rollout-and-verify")
            assert token == "fixture-token"
            if selected == ["api"]:
                assert (
                    self.receipt["backup_evidence"]["identifier"]
                    == BACKUP["identifier"]
                )
            else:
                assert self.receipt["schema_readback"]["revision"] == "fixture-head"

    def migrate(installer, selected):
        effects.append("migrate")
        assert selected == ["api", "domain"]
        assert installer.receipt["delivery_receipt"]["source_revision"] == SOURCE

    monkeypatch.setattr(automatic_release, "prepare", prepare)
    monkeypatch.setattr(
        automatic_release,
        "verify_files",
        lambda *args: {
            "source_revision": SOURCE,
            "schema": {"observed": {"head": "fixture-head"}},
        },
    )
    monkeypatch.setattr(automatic_release, "validate", lambda *args, **kwargs: None)
    monkeypatch.setattr(automatic_release, "Installer", Installer)
    monkeypatch.setattr(automatic_release, "retain", lambda installer: None)
    monkeypatch.setattr(automatic_release, "migrate_under_claim", migrate)

    class Fence:
        def __init__(self, installer):
            pass

        def finalize(self, selected):
            effects.append("finalize")

        def read(self):
            return None, None

    monkeypatch.setattr(automatic_release, "ReleaseFence", Fence)
    monkeypatch.setattr(
        automatic_release, "local_lock", lambda _: contextlib.nullcontext()
    )
    return (
        directory,
        environment_path,
        preflight,
        tmp_path / "private",
        effects,
        observed_backup,
    )


def promote(inputs, selected=None, token="fixture-token"):
    directory, environment, preflight, output, _, _ = inputs
    return automatic_release.promote(
        directory,
        environment,
        SOURCE,
        SHA256,
        selected or ["api", "domain"],
        preflight,
        output,
        token,
        account="000000000000",
        region="us-east-1",
    )


def test_same_run_backup_claim_migration_and_rollout_order(release_inputs):
    promote(release_inputs)
    assert release_inputs[4] == [
        "check-artifact-role-backup",
        "check-target",
        "acquire-lock",
        "claim",
        "migrate",
        "rollout-and-verify",
        "finalize",
        "release-lock",
    ]


@pytest.mark.parametrize(
    ("selected", "scope"),
    [
        (["controller", "domain"], ["controller"]),
        (["monitor", "domain"], ["monitor"]),
        (["executor", "paid-worker", "domain"], ["executor", "paid-worker"]),
        (["domain"], ["domain"]),
    ],
)
def test_other_domain_components_read_schema_without_migration(
    release_inputs, monkeypatch, selected, scope
):
    preflight = release_inputs[2]
    record = json.loads(preflight.read_text())
    record["applicable"] = []
    record.pop("backup_evidence")
    preflight.write_text(json.dumps(record))
    monkeypatch.setattr(
        automatic_release,
        "migrate_under_claim",
        lambda *args: pytest.fail("Unselected migration ran"),
    )
    promote(release_inputs, selected)
    assert release_inputs[4] == [
        "check-artifact-role-backup",
        "check-target",
        "acquire-lock",
        "claim",
        "schema-readback",
        "read-live-schema",
        "rollout-and-verify",
        "finalize",
        "release-lock",
    ]
    assert automatic_release.scoped_components(selected) == scope


@pytest.mark.parametrize("mismatch", ["revision", "schema", "database"])
def test_incompatible_installed_schema_refuses_before_non_api_rollout(
    release_inputs, monkeypatch, mismatch
):
    preflight = release_inputs[2]
    record = json.loads(preflight.read_text())
    record["applicable"] = []
    record.pop("backup_evidence")
    preflight.write_text(json.dumps(record))
    if mismatch == "revision":
        monkeypatch.setattr(
            automatic_release,
            "verify_files",
            lambda *args: {
                "source_revision": SOURCE,
                "schema": {"observed": {"head": "uninstalled-head"}},
            },
        )
    else:
        environment = yaml.safe_load(release_inputs[1].read_text())
        environment["database"][mismatch] = "another-target"
        release_inputs[1].write_text(yaml.safe_dump(environment))
    with pytest.raises(Refusal, match="Installed API schema"):
        promote(release_inputs, ["controller", "domain"])
    assert release_inputs[4][-2:] == ["read-live-schema", "retain-lock"]
    assert "rollout-and-verify" not in release_inputs[4]


def test_schema_readback_cannot_replace_an_api_migration(
    tmp_path, environment, release
):
    installer, cluster = test_scoped_release.scoped.__wrapped__(
        tmp_path, environment, release
    )
    installer.receipt.pop("migration")
    installer.receipt["schema_readback"] = {
        "revision": release["schema"]["observed"]["head"],
        "schema": environment["database"]["schema"],
        "database": environment["database"]["database"],
    }
    installer.receipt["promotion"] = {"key": "fixture"}
    with pytest.raises(Refusal, match="completed migration"):
        installer.scoped_release(["api"], "fixture-token")
    assert cluster.calls == []


@pytest.mark.parametrize(
    "failure",
    [
        "missing-token",
        "wrong-source",
        "wrong-backup",
        "missing-backup",
        "migration-only",
        "skypilot",
        "no-delivery",
        "prior-receipt",
    ],
)
def test_refuses_incomplete_release_before_claim(release_inputs, failure):
    directory, _, preflight, output, effects, observed_backup = release_inputs
    selected = ["api", "domain"]
    token = "fixture-token"
    if failure == "missing-token":
        token = ""
    elif failure == "wrong-source":
        record = json.loads(preflight.read_text())
        record["source_revision"] = "f" * 40
        preflight.write_text(json.dumps(record))
    elif failure == "wrong-backup":
        observed_backup["source_resource_id"] = "replaced"
    elif failure == "missing-backup":
        observed_backup.clear()
    elif failure == "migration-only":
        selected = ["migrations"]
    elif failure == "skypilot":
        selected = ["api", "migrations"]
    elif failure == "no-delivery":
        (directory / "delivery-receipt.json").unlink()
    else:
        output.mkdir()
        (output / "receipt.json").write_text("{}")
    with pytest.raises((Refusal, FileNotFoundError)):
        promote(release_inputs, selected, token)
    assert "acquire-lock" not in effects


def test_migration_interruption_retains_lock_and_skips_rollout(
    release_inputs, monkeypatch
):
    def interrupted(*args):
        release_inputs[4].append("migrate")
        raise Refusal("Migration Job outcome unknown")

    monkeypatch.setattr(automatic_release, "migrate_under_claim", interrupted)
    with pytest.raises(Refusal, match="outcome unknown"):
        promote(release_inputs)
    assert release_inputs[4][-3:] == ["claim", "migrate", "retain-lock"]
    assert "rollout-and-verify" not in release_inputs[4]


@pytest.mark.parametrize(
    ("selected", "images"),
    [
        (["api", "domain"], {"superplane-api"}),
        (["api", "paid-worker", "domain"], {"superplane-api"}),
        (["controller", "domain"], {"superplane-controller", "superplane-api"}),
    ],
)
@pytest.mark.parametrize("prerequisite_failure", [False, True])
def test_real_fence_and_scoped_rollout_share_claim(
    tmp_path, environment, release, monkeypatch, selected, images, prerequisite_failure
):
    installer, store, _ = test_release_fence.promotion.__wrapped__(
        tmp_path / "attempt", environment, release
    )
    cluster = test_scoped_release.Cluster(installer.docs)

    def kube(*args, **kwargs):
        if args[0] == "exec":
            return SimpleNamespace(
                stdout=json.dumps(
                    {
                        "revision": installer.lock["schema"]["observed"]["head"],
                        "schema": installer.env["database"]["schema"],
                        "database": installer.env["database"]["database"],
                    }
                )
            )
        return cluster.kube(*args, **kwargs)

    installer.kube = kube
    installer.verify_deployment_identity = lambda: None
    installer.preflight = lambda: None
    installer.exclusive = lambda: contextlib.nullcontext()
    checks = []

    def migrate():
        assert "api" in selected
        checks.append("migration")
        installer.receipt["migration"] = {
            "schema": installer.lock["schema"]["observed"]["head"]
        }

    installer.migrate = migrate

    def private():
        checks.append("private")
        installer.receipt["private_verification"] = {"health": True}

    def verify(token):
        checks.append(("authenticated", token))
        installer.receipt["verification"] = {"authenticated": True}

    installer.private_services = private
    installer.verify = verify
    directory = tmp_path / "artifact"
    directory.mkdir()
    source = installer.lock["source_revision"]
    (directory / "delivery-receipt.json").write_text(
        json.dumps({"source_revision": source})
    )
    preflight = tmp_path / "preflight.json"
    preflight.write_text(
        json.dumps(
            {
                "source_revision": source,
                "lock_sha256": SHA256,
                "applicable": ["superplane"] if "api" in selected else [],
                **({"backup_evidence": BACKUP} if "api" in selected else {}),
            }
        )
    )
    environment_path = tmp_path / "environment.yaml"
    environment_path.write_text(yaml.safe_dump(environment))
    monkeypatch.setattr(
        automatic_release,
        "prepare",
        lambda *args, **kwargs: (
            {"backup_evidence": BACKUP} if "api" in selected else {}
        ),
    )
    monkeypatch.setattr(automatic_release, "verify_files", lambda *args: installer.lock)
    monkeypatch.setattr(automatic_release, "validate", lambda *args, **kwargs: None)
    monkeypatch.setattr(automatic_release, "Installer", lambda *args: installer)
    monkeypatch.setattr(
        automatic_release, "local_lock", lambda _: contextlib.nullcontext()
    )

    def run():
        return automatic_release.promote(
            directory,
            environment_path,
            source,
            SHA256,
            selected,
            preflight,
            installer.directory,
            "fixture-token",
            account=environment["account_id"],
            region=environment["region"],
        )

    if prerequisite_failure:
        prepared = automatic_release.prepare

        def unavailable(*args, **kwargs):
            raise Refusal("prerequisite temporarily unavailable")

        monkeypatch.setattr(automatic_release, "prepare", unavailable)
        with pytest.raises(Refusal, match="prerequisite temporarily unavailable"):
            run()
        assert not store.writes
        assert not cluster.calls
        assert store.read(ReleaseFence(installer).key) == (None, None)
        monkeypatch.setattr(automatic_release, "prepare", prepared)
        monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")

    with pytest.raises(Refusal, match="target/runtime readiness"):
        run()
    current, _ = store.read(ReleaseFence(installer).key)
    assert current["completed"] == (["migration"] if "api" in selected else []) + [
        "rollout",
        "private-verification",
        "verification",
    ]
    assert current["status"] == "domain-checked"
    assert set(current["rollout_images"]) == images
    assert checks == (["migration"] if "api" in selected else []) + [
        "private",
        ("authenticated", "fixture-token"),
    ]
    if "api" not in selected:
        assert current["schema_readback"] == {
            "revision": installer.lock["schema"]["observed"]["head"],
            "schema": environment["database"]["schema"],
            "database": environment["database"]["database"],
        }


@pytest.mark.parametrize(
    ("token", "replay_case"),
    [
        ("verified-user", "incomplete"),
        ("verified-user", "legacy-verified"),
        ("invalid-user", None),
    ],
)
def test_automatic_rollout_performs_real_authenticated_readiness(
    tmp_path, environment, release, monkeypatch, token, replay_case
):
    source = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    release["source_revision"] = source
    output = tmp_path / "attempt"
    output.mkdir(mode=0o700)
    installer, cluster, _, calls = test_scoped_release.verified_scoped.__wrapped__(
        output, environment, release, monkeypatch
    )
    if token == "invalid-user":
        installer.env["timeout_seconds"] = 0
    installer.receipt.pop("migration")
    store = test_release_fence.Store()
    store.attach(installer)
    original_kube = installer.kube

    def kube(*args, **kwargs):
        if args[:2] == ("exec", "deployment/superplane-api") and args[-3:] == (
            "-m",
            "app.installation",
            "database",
        ):
            calls.append(args)
            return SimpleNamespace(
                stdout=json.dumps(
                    {
                        "revision": release["schema"]["observed"]["head"],
                        "schema": installer.env["database"]["schema"],
                        "database": installer.env["database"]["database"],
                    }
                )
            )
        return original_kube(*args, **kwargs)

    installer.kube = kube
    installer.preflight = lambda: None
    installer.exclusive = lambda: contextlib.nullcontext()
    directory = tmp_path / "artifact"
    directory.mkdir()
    (directory / "delivery-receipt.json").write_text(
        json.dumps({"source_revision": source})
    )
    environment_path = tmp_path / "environment.yaml"
    environment_path.write_text(yaml.safe_dump(installer.env))
    preflight = tmp_path / "preflight.json"
    preflight.write_text(
        json.dumps({"source_revision": source, "lock_sha256": SHA256, "applicable": []})
    )
    monkeypatch.setattr(automatic_release, "prepare", lambda *args, **kwargs: {})
    monkeypatch.setattr(automatic_release, "verify_files", lambda *args: release)
    monkeypatch.setattr(automatic_release, "validate", lambda *args, **kwargs: None)
    monkeypatch.setattr(automatic_release, "Installer", lambda *args: installer)
    monkeypatch.setattr(
        automatic_release, "local_lock", lambda _: contextlib.nullcontext()
    )

    def run():
        return automatic_release.promote(
            directory,
            environment_path,
            source,
            SHA256,
            ["controller", "domain"],
            preflight,
            output,
            token,
            account=installer.env["account_id"],
            region=installer.env["region"],
        )

    if token == "invalid-user":
        with pytest.raises(Refusal, match="Public authenticated management checks"):
            run()
    else:
        with pytest.raises(Refusal, match="target/runtime readiness"):
            run()

    current, _ = store.read(ReleaseFence(installer).key)
    if token == "invalid-user":
        assert current["status"] == "failed"
        assert current["completed"] == ["rollout", "private-verification"]
        assert "verification" not in current
        assert any(
            call[0] == "http"
            and call[1].endswith("/orgs/current")
            and call[2] == {"Authorization": "Bearer invalid-user"}
            for call in calls
        )
        return
    assert current["status"] == "domain-checked"
    assert current["completed"] == [
        "rollout",
        "private-verification",
        "verification",
    ]
    assert set(current["rollout_images"]) == {"superplane-controller", "superplane-api"}
    assert installer.receipt["private_verification"]["skypilot_authenticated_health"]
    assert installer.receipt["verification"]["authenticated"] is True
    assert installer.receipt["verification"]["workspace_execution_ready"] is False
    assert installer.receipt["verification"]["workspace_id"] is None
    assert installer.receipt["private_verification"]["serving_workload_ready"] is False
    assert installer.receipt["status"] != "installed-and-verified"
    assert store.read(installer.lock_key)[0]["run_id"] == installer.run_id
    assert any(call[-3:] == ("-m", "app.installation", "database") for call in calls)
    assert any(
        call[0] == "http"
        and call[1].endswith("/orgs/current")
        and call[2] == {"Authorization": "Bearer verified-user"}
        for call in calls
    )
    assert not any(
        action in call
        for call in calls
        for action in ("create-workspace", "run", "allocate", "launch")
    )
    assert not [call for call in cluster.calls if call[0] == "create"]

    store.objects.pop(installer.lock_key)
    if replay_case == "legacy-verified":
        store.objects[ReleaseFence(installer).key] = (
            {**current, "status": "verified"},
            store.read(ReleaseFence(installer).key)[1],
        )
    retry_path = tmp_path / "retry"
    retry_path.mkdir(mode=0o700)
    retry = test_release_fence.Installer(installer.env, release, retry_path)
    retry.read_s3_json = store.read
    retry.aws = store.aws
    retry.verify_deployment_identity = lambda: None
    monkeypatch.setattr(automatic_release, "Installer", lambda *args: retry)
    before_writes = len(store.writes)
    before_calls = list(cluster.calls)

    def replay():
        return automatic_release.promote(
            directory,
            environment_path,
            source,
            SHA256,
            ["controller", "domain"],
            preflight,
            retry_path,
            "verified-user",
            account=installer.env["account_id"],
            region=installer.env["region"],
        )

    failure = (
        "target/runtime readiness"
        if replay_case == "legacy-verified"
        else "No matching finalized release"
    )
    with pytest.raises(Refusal, match=failure):
        replay()
    assert len(store.writes) == before_writes
    assert cluster.calls == before_calls


@pytest.mark.parametrize("component", ["controller", "skypilot"])
@pytest.mark.parametrize("schema_result", ["compatible", "incompatible", "interrupted"])
def test_remote_recovery_preserves_interrupted_rollout_during_schema_readback(
    tmp_path, environment, release, monkeypatch, component, schema_result
):
    from . import test_skypilot_upgrade

    source = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    release["source_revision"] = source
    (tmp_path / "runner").mkdir(mode=0o700)
    if component == "skypilot":
        installer, cluster, store, _ = test_skypilot_upgrade.upgrade.__wrapped__(
            tmp_path / "runner", environment, release, monkeypatch
        )
    else:
        installer, cluster, _, _ = test_scoped_release.verified_scoped.__wrapped__(
            tmp_path / "runner", environment, release, monkeypatch
        )
        installer.receipt.pop("migration")
        store = test_release_fence.Store()
        store.attach(installer)
    deployment = "skypilot-api" if component == "skypilot" else "superplane-controller"
    cluster.objects[("Deployment", deployment)]["spec"]["template"]["spec"][
        "containers"
    ][-1]["image"] = "previous@sha256:" + "f" * 64
    original_kube = installer.kube
    interrupted = False
    readback_result = "compatible"

    def kube(*args, **kwargs):
        nonlocal interrupted
        if args[:2] == ("exec", "deployment/superplane-api") and args[-1] == "database":
            if readback_result == "interrupted":
                raise SystemExit("runner lost during schema readback")
            return SimpleNamespace(
                stdout=json.dumps(
                    {
                        "revision": release["schema"]["observed"]["head"]
                        if readback_result == "compatible"
                        else "incompatible-head",
                        "schema": installer.env["database"]["schema"],
                        "database": installer.env["database"]["database"],
                    }
                )
            )
        result = original_kube(*args, **kwargs)
        if (
            not interrupted
            and args[0] in {"apply", "create"}
            and yaml.safe_load(kwargs["data"])["kind"] == "Deployment"
        ):
            interrupted = True
            raise SystemExit("lost deployment acknowledgement")
        return result

    installer.kube = kube
    installer.preflight = lambda: None
    installer.exclusive = lambda: contextlib.nullcontext()
    installer.receipt_path.unlink(missing_ok=True)
    directory = tmp_path / "artifact"
    directory.mkdir()
    (directory / "delivery-receipt.json").write_text(
        json.dumps({"source_revision": source})
    )
    environment_path = tmp_path / "environment.yaml"
    environment_path.write_text(yaml.safe_dump(installer.env))
    preflight = tmp_path / "preflight.json"
    preflight.write_text(
        json.dumps(
            {
                "source_revision": source,
                "lock_sha256": SHA256,
                "applicable": ["skypilot"] if component == "skypilot" else [],
                "backup_evidence": BACKUP,
            }
        )
    )
    monkeypatch.setattr(
        automatic_release,
        "prepare",
        lambda *args, **kwargs: {"backup_evidence": BACKUP},
    )
    monkeypatch.setattr(automatic_release, "verify_files", lambda *args: installer.lock)
    monkeypatch.setattr(automatic_release, "Installer", lambda *args: installer)

    def run(output, **kwargs):
        return automatic_release.promote(
            directory,
            environment_path,
            source,
            SHA256,
            ["domain", component],
            preflight,
            output,
            "verified-user",
            account=installer.env["account_id"],
            region=installer.env["region"],
            **kwargs,
        )

    with pytest.raises(SystemExit, match="lost deployment acknowledgement"):
        run(installer.directory)
    journal_key = installer.recovery_journal.key
    remote, _ = store.read(journal_key)
    assert remote["stage"] == "rollout"
    assert "rollout" not in remote["completed"]
    assert remote["pending_object"]["kind"] == "Deployment"
    effects = [call for call in cluster.calls if call[0] in {"apply", "create"}]
    shutil.rmtree(installer.directory)

    def replacement(env, lock, output):
        recovered = Installer(env, lock, output)
        recovered.verify_deployment_identity = lambda: None
        recovered.aws, recovered.read_s3_json = store.aws, store.read
        recovered.kube = kube
        recovered.target = lambda: None
        recovered.secrets = lambda: None
        recovered.backup_evidence = lambda: recovered.receipt.update(
            backup_evidence=BACKUP
        )
        return recovered

    monkeypatch.setattr(automatic_release, "Installer", replacement)
    for attempt, readback_result in enumerate([schema_result, "compatible"]):
        write_count = len(store.writes)
        error = SystemExit if readback_result == "interrupted" else Refusal
        message = (
            "runner lost during schema readback"
            if readback_result == "interrupted"
            else "Installed API schema"
            if readback_result == "incompatible"
            else "Rollout does not match"
        )
        output = tmp_path / f"replacement-{attempt}"
        try:
            with pytest.raises(error, match=message):
                run(
                    output,
                    resume_run=installer.run_id,
                    confirm_stopped=installer.run_id,
                )
        finally:
            assert [
                call for call in cluster.calls if call[0] in {"apply", "create"}
            ] == effects
        journals = [
            value for key, value in store.writes[write_count:] if key == journal_key
        ]
        assert journals and all(value["stage"] == "rollout" for value in journals)
        assert all("rollout" not in value["completed"] for value in journals)
        assert store.read(installer.lock_key)[0]["run_id"] == installer.run_id
        assert store.read(ReleaseFence(installer).key)[0]["status"] != "verified"
        shutil.rmtree(output)


def test_workflow_orders_composed_mutation_after_receipts():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    job = jobs["automatic-domain-release"]
    assert job["needs"] == [
        "select-release",
        "release-artifact",
        "delivery-gate",
        "migration-preflight",
    ]
    assert "github.event_name == 'push'" in job["if"]
    assert "needs.migration-preflight.result == 'success'" in job["if"]
    assert "needs.delivery-gate.result == 'success'" in job["if"]
    assert (
        "contains(fromJSON(needs.select-release.outputs.components), 'domain')"
        in job["if"]
    )
    downloads = [
        step["with"]["artifact-ids"]
        for step in job["steps"]
        if step.get("uses") == "actions/download-artifact@v4"
    ]
    assert len(downloads) == 3
    assert downloads == [
        "${{ needs.release-artifact.outputs.artifact_id }}",
        "${{ needs.delivery-gate.outputs.artifact_id }}",
        "${{ needs.migration-preflight.outputs.artifact_id }}",
    ]
    command = next(
        step["run"]
        for step in job["steps"]
        if "installation.automatic_release" in step.get("run", "")
    )
    assert "--preflight" in command and "--expected-sha256" in command
    assert "SUPERPLANE_VERIFICATION_TOKEN" in next(
        step["env"]
        for step in job["steps"]
        if step.get("name", "").startswith("Recheck protected")
    )
    assert "RELEASE_ATTEMPT" not in command and "--replay" not in command
