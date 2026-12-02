"""Run V10 rollback inside the protected Actions job and retain restoration intent."""

from __future__ import annotations

import importlib.util
import hashlib
import json
import re
import subprocess
import tempfile
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener
from uuid import uuid4

from tests.e2e.cli_uplift.deployment_provenance import immutable_source
from tests.e2e.cli_uplift.ports import AwsPort
from tests.e2e.product_onboarding.product_completion_authorization import (
    NoRedirect,
    _response,
)
from tests.e2e.product_onboarding.product_completion_observe import compatible_source
from tests.e2e.product_onboarding.product_rollback_artifacts import (
    is_ancestor,
    qualification,
    read_baseline,
)
from tests.e2e.product_onboarding.product_v02_record import private_json
from tests.e2e.product_onboarding.product_operation_observer import operation_inventory
from tests.e2e.product_onboarding.product_v06_live import api_json
from tests.e2e.product_onboarding.product_v07_live import scope_url

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "v10_compatible_switch",
    ROOT / "modules/gateway/scripts/product-profile-recovery.py",
)
switch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(switch)


def saved_product(provider, fixture):
    """Read saved values, every history entry and stored receipts independently."""
    from urllib.parse import quote

    def read(suffix=""):
        return api_json(
            provider.request,
            provider.observer,
            "get",
            scope_url(provider.base_url, fixture, suffix),
        )

    profile = read()
    if any(
        profile.get(key) != fixture[key]
        for key in ("tenant_id", "product_id", "project_id")
    ):
        raise ValueError("V10 saved Product readback has another scope")
    history, cursor, seen = [], None, set()
    for _ in range(10):
        page = read(
            "/changes?limit=100"
            + ("&cursor=" + quote(cursor, safe="") if cursor else "")
        )
        items = page.get("items")
        if not isinstance(items, list) or len(items) > 100 or "next_cursor" not in page:
            raise ValueError("V10 Product history readback is incomplete")
        for item in items:
            revision = item.get("revision")
            if type(revision) is not int or revision < 1 or revision in seen:
                raise ValueError(
                    "V10 Product history has an invalid or repeated revision"
                )
            history.append(item)
            seen.add(revision)
        next_cursor = page["next_cursor"]
        if next_cursor is None:
            break
        if (
            not items
            or not isinstance(next_cursor, str)
            or not next_cursor
            or next_cursor == cursor
        ):
            raise ValueError("V10 Product history has an invalid continuation")
        cursor = next_cursor
    else:
        raise ValueError("V10 Product history exceeded its readback bound")
    if not history:
        raise ValueError("V10 Product has no creation history")
    revisions = {
        str(revision): read("/revisions/" + str(revision)) for revision in sorted(seen)
    }
    observer_fixture = {**fixture, "observer": provider.observer}
    result = {
        "profile": profile,
        "history": history,
        "revisions": revisions,
        "operations": operation_inventory(
            provider, observer_fixture, SimpleNamespace(request=lambda value: value)
        ),
    }
    if fixture.get("session_id"):
        result["session"] = read(
            "/onboarding-sessions/" + quote(fixture["session_id"], safe="")
        )
    return result


def execution_identity(environment):
    """An artifact workflow and this regression workflow have separate revisions."""
    run_id = (
        f"product-{environment['GITHUB_RUN_ID']}-{environment['GITHUB_RUN_ATTEMPT']}"
    )
    revision = environment.get("GITHUB_WORKFLOW_SHA", "")
    repository = environment.get("GITHUB_REPOSITORY", "")
    ref = environment.get("GITHUB_WORKFLOW_REF", "")
    allowed = {
        f"{repository}/.github/workflows/{name}@refs/heads/main"
        for name in (
            "product-profile-regression.yml",
            "product-profile-regression-standalone.yml",
        )
    }
    if (
        environment.get("GITHUB_ACTIONS") != "true"
        or environment.get("GITHUB_REF") != "refs/heads/main"
        or environment.get("GITHUB_EVENT_NAME") not in ("workflow_dispatch", "schedule")
        or not re.fullmatch(r"product-[1-9][0-9]{0,19}-[1-9][0-9]{0,5}", run_id)
        or not re.fullmatch(r"[a-f0-9]{40}", revision)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
        or ref not in allowed
    ):
        raise ValueError(
            "V10 rollback requires its protected main-branch regression job"
        )
    return {"run_id": run_id, "workflow_revision": revision, "repository": repository}


def deployment_session(environment, *, opener=None, sts=None, session_factory=None):
    """Exchange this job's OIDC directly; never borrow ambient deployment credentials."""
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config

    identity = execution_identity(environment)
    role = environment.get("ADP_DEPLOY_ROLE_ARN", "")
    match = re.fullmatch(
        r"arn:aws:iam::([0-9]{12}):role/(adp-[a-z0-9-]+-trusted-deployment)", role
    )
    oidc = urlsplit(environment.get("ACTIONS_ID_TOKEN_REQUEST_URL", ""))
    if (
        not match
        or match[1] != environment.get("ACCOUNT_ID")
        or not re.fullmatch(
            r"[a-z]{2}(?:-[a-z]+)+-[0-9]+", environment.get("PRODUCT_TARGET_REGION", "")
        )
        or oidc.scheme != "https"
        or not oidc.hostname
        or not oidc.hostname.endswith(".actions.githubusercontent.com")
        or oidc.username
        or oidc.password
        or oidc.fragment
        or not environment.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    ):
        raise ValueError(
            "V10 rollback has no matching protected deployment role or OIDC endpoint"
        )
    opener = opener or build_opener(NoRedirect())
    token = _response(
        opener,
        Request(
            environment["ACTIONS_ID_TOKEN_REQUEST_URL"]
            + ("&" if oidc.query else "?")
            + urlencode({"audience": "sts.amazonaws.com"}),
            headers={
                "Authorization": "Bearer "
                + environment["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]
            },
        ),
    ).get("value")
    if (
        not isinstance(token, str)
        or not token
        or len(token) > 16384
        or any(char.isspace() for char in token)
    ):
        raise ValueError("V10 rollback received no valid GitHub identity token")
    sts = sts or boto3.client(
        "sts",
        region_name=environment["PRODUCT_TARGET_REGION"],
        config=Config(signature_version=UNSIGNED),
    )
    try:
        credentials = sts.assume_role_with_web_identity(
            RoleArn=role,
            RoleSessionName=identity["run_id"],
            WebIdentityToken=token,
            DurationSeconds=3600,
        )["Credentials"]
        session = (session_factory or boto3.Session)(
            aws_access_key_id=credentials["AccessKeyId"],
            aws_secret_access_key=credentials["SecretAccessKey"],
            aws_session_token=credentials["SessionToken"],
            region_name=environment["PRODUCT_TARGET_REGION"],
        )
        caller = session.client("sts").get_caller_identity()
    except Exception as error:
        code = (
            getattr(error, "response", {})
            .get("Error", {})
            .get("Code", type(error).__name__)
        )
        raise RuntimeError("V10 deployment identity failed: " + code) from None
    if (
        caller.get("Account") != match[1]
        or caller.get("Arn")
        != f"arn:aws:sts::{match[1]}:assumed-role/{match[2]}/{identity['run_id']}"
    ):
        raise ValueError("V10 rollback received another deployment identity")
    return session


def cluster_description(session, artifact):
    cluster, namespace = artifact["resource_id"].split("/")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}", cluster) or not re.fullmatch(
        r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", namespace
    ):
        raise ValueError("V10 rollback has an invalid release target")
    description = session.client("eks").describe_cluster(name=cluster)["cluster"]
    if (
        description.get("name") != cluster
        or description.get("status") != "ACTIVE"
        or description.get("arn")
        != f"arn:aws:eks:{artifact['region']}:{artifact['account_id']}:cluster/{cluster}"
    ):
        raise ValueError("V10 rollback cluster differs from its signed release")
    return description, namespace


def observe_runtime(session, artifact, admissions, proof_url):
    from src.orchestration.deployment_runtime_contract import ReleaseArtifact
    from src.orchestration.deployment_runtime_reader import KubernetesRuntime

    description, namespace = cluster_description(session, artifact)
    signed = ReleaseArtifact.model_validate(artifact)
    expected = signed.model_copy(
        update={
            "product_profile_enabled": admissions,
            "product_onboarding_enabled": admissions
            and signed.product_onboarding_enabled,
        }
    )
    runtime = KubernetesRuntime(
        session, description, namespace, proof_invoke_url=proof_url
    )
    try:
        pods, head = runtime.gateway(
            digest=signed.image_digest,
            source_revision=signed.source_revision,
            account=signed.account_id,
            region=signed.region,
            product=expected,
        )
    finally:
        runtime.close()
    if not pods or head != signed.migration_head:
        raise ValueError(
            "V10 rollback runtime or schema differs from its signed artifact"
        )
    return {
        "pod_uids": pods,
        "migration_head": head,
        "source_revision": signed.source_revision,
        "workflow_revision": signed.workflow_revision,
        "image_digest": signed.image_digest,
        "product_profile_enabled": admissions,
        "product_onboarding_enabled": expected.product_onboarding_enabled,
        "account_id": signed.account_id,
        "region": signed.region,
        "resource_id": signed.resource_id,
    }


def protected_switch(
    environment,
    candidate,
    baseline,
    phase,
    *,
    record,
    session_factory=deployment_session,
    execute=subprocess.run,
):
    """Reuse the deployment script's compare-and-swap and rollout checks."""
    from src.orchestration.deployment_runtime_reader import eks_token

    if phase not in ("quiesce", "baseline", "candidate"):
        raise ValueError("Unknown V10 rollback phase")
    session = session_factory(environment)
    description, namespace = cluster_description(session, candidate)
    repository = f"{candidate['account_id']}.dkr.ecr.{candidate['region']}.amazonaws.com/adp-gateway"
    candidate_image, baseline_image = (
        repository + "@" + item["image_digest"] for item in (candidate, baseline)
    )

    def run(arguments, payload=None):
        # Credentials and EKS tokens are never command arguments or evidence.
        # Each command receives a fresh token in a temporary private kubeconfig.
        with tempfile.TemporaryDirectory(prefix="product-release-kube-") as directory:
            kubeconfig = Path(directory) / "config.json"
            private_json(
                kubeconfig,
                {
                    "apiVersion": "v1",
                    "kind": "Config",
                    "current-context": "release",
                    "clusters": [
                        {
                            "name": "release",
                            "cluster": {
                                "server": description["endpoint"],
                                "certificate-authority-data": description[
                                    "certificateAuthority"
                                ]["data"],
                            },
                        }
                    ],
                    "users": [
                        {
                            "name": "release",
                            "user": {"token": eks_token(session, description["name"])},
                        }
                    ],
                    "contexts": [
                        {
                            "name": "release",
                            "context": {"cluster": "release", "user": "release"},
                        }
                    ],
                },
            )
            result = execute(
                ["kubectl", "--kubeconfig", str(kubeconfig), *arguments],
                input=payload,
                capture_output=True,
                text=True,
                timeout=930,
                check=False,
            )
            record(
                {
                    "arguments": arguments,
                    "returncode": result.returncode,
                    "stdout_sha256": hashlib.sha256(result.stdout.encode()).hexdigest(),
                    "stderr": result.stderr[:8192],
                }
            )
            if result.returncode:
                raise RuntimeError(
                    "V10 protected switch command failed; inspect its private diagnostics"
                )
            return result.stdout

    current, desired = (
        (baseline_image, candidate_image)
        if phase == "candidate"
        else (candidate_image, baseline_image)
    )
    if phase == "quiesce":
        desired = current
    return switch.switch_compatible(
        namespace,
        current,
        desired,
        restore=phase == "candidate",
        quiesce=phase == "quiesce",
        onboarding_enabled=candidate["product_onboarding_enabled"],
        run=run,
    )


class ReleaseRollback:
    """The fixture's existing S3 ownership journal also owns candidate restoration."""

    def __init__(
        self,
        provider,
        environment,
        directory,
        *,
        read_saved,
        session=None,
        store=None,
        observe=observe_runtime,
        deploy=protected_switch,
    ):
        import boto3
        from deployment_evidence.store import EvidenceStore

        self.provider, self.environment, self.directory, self.read_saved = (
            provider,
            environment,
            Path(directory),
            read_saved,
        )
        self.execution = execution_identity(environment)
        self.session = session or boto3.Session(
            region_name=environment["PRODUCT_TARGET_REGION"]
        )
        self.aws = AwsPort(environment["PRODUCT_TARGET_REGION"], session=self.session)
        self.store = store or EvidenceStore(s3=self.session.client("s3"))
        self.observe, self.deploy = observe, deploy
        self.record = deepcopy(provider.state.document.get("release_recovery"))
        self.commands = []
        if self.record is not None:
            if (
                self.record.get("execution") != self.execution
                or self.record.get("suite_id") != environment.get("PRODUCT_SUITE_ID")
                or self.record.get("source_revision")
                != provider.binding["source_revision"]
                or any(
                    self.record.get("owned", {}).get(key) != provider.binding[key]
                    for key in ("run_id", "tenant_id")
                )
            ):
                raise ValueError(
                    "V10 restoration belongs to another owned execution or suite"
                )

    def save(self, **changes):
        self.record.update(changes)
        self.provider.state.save(
            {**self.provider.state.document, "release_recovery": deepcopy(self.record)}
        )

    def read_candidate(self):
        from src.orchestration.deployment_runtime_contract import ReleaseArtifact

        env = self.environment
        result = self.store.read(
            account=env["ACCOUNT_ID"],
            environment=env["ENVIRONMENT"],
            region=env["PRODUCT_TARGET_REGION"],
            repository=env["GITHUB_REPOSITORY"],
            repository_id=int(env["GITHUB_REPOSITORY_ID"]),
            run_id=int(env["PRODUCT_BACKEND_RELEASE_RUN_ID"]),
            attempt=int(env["PRODUCT_BACKEND_RELEASE_ATTEMPT"]),
            kind="release",
            name="gateway-backend",
            workflow_path=".github/workflows/gateway-deploy.yml",
            workflow_revision=env["PRODUCT_BACKEND_RELEASE_WORKFLOW_REVISION"],
        )
        if result is None or "versionId=" not in result[2]:
            raise ValueError("V10 candidate has no immutable signed release receipt")
        candidate = ReleaseArtifact.model_validate_json(result[0]).model_dump(
            mode="json"
        )
        expected = {
            "component": "gateway-backend",
            "account_id": env["ACCOUNT_ID"],
            "region": env["PRODUCT_TARGET_REGION"],
            "repository_id": int(env["GITHUB_REPOSITORY_ID"]),
            "run_id": int(env["PRODUCT_BACKEND_RELEASE_RUN_ID"]),
            "run_attempt": int(env["PRODUCT_BACKEND_RELEASE_ATTEMPT"]),
            "workflow_revision": env["PRODUCT_BACKEND_RELEASE_WORKFLOW_REVISION"],
            "workflow_path": ".github/workflows/gateway-deploy.yml",
        }
        if (
            any(candidate[key] != value for key, value in expected.items())
            or candidate["product_profile_enabled"] is not True
            or candidate["product_onboarding_enabled"] is not True
        ):
            raise ValueError(
                "V10 candidate differs from the selected onboarding release"
            )
        compatible_source(
            candidate["source_revision"],
            env["PRODUCT_EXPECTED_REVISION"],
            "gateway-backend",
        )
        return candidate, result[2]

    def qualify(self, runtime):
        candidate, candidate_ref = self.read_candidate()
        selected = json.loads(self.environment["PRODUCT_V10_ROLLBACK_BASELINE"])
        baseline, baseline_ref = read_baseline(
            self.aws,
            account=candidate["account_id"],
            region=candidate["region"],
            repository=self.execution["repository"],
            repository_id=candidate["repository_id"],
            selection=selected,
        )
        target = {
            "account": candidate["account_id"],
            "image_repository": f"{candidate['account_id']}.dkr.ecr.{candidate['region']}.amazonaws.com/adp-gateway",
        }
        images = {
            item["source_revision"]: item["image_digest"]
            for item in (candidate, baseline)
        }

        def resolve(source):
            return (
                images[source]
                if immutable_source(self.aws, target, images[source])["source_sha"]
                == source
                else None
            )

        qualification.compatible(
            candidate, baseline, runtime, is_ancestor=is_ancestor, resolve_image=resolve
        )
        return candidate, candidate_ref, baseline, baseline_ref

    def prepare(self, fixture):
        if self.record is not None:
            raise ValueError("An existing V10 rollback must be recovered, not replayed")
        candidate, _reference = self.read_candidate()
        runtime = self.observe(
            self.session, candidate, True, self.provider.binding["internal_invoke_url"]
        )
        candidate, candidate_ref, baseline, baseline_ref = self.qualify(runtime)
        self.record = {
            "execution": self.execution,
            "source_revision": fixture["source_revision"],
            "suite_id": self.environment["PRODUCT_SUITE_ID"],
            "candidate": candidate,
            "candidate_ref": candidate_ref,
            "baseline": baseline,
            "baseline_ref": baseline_ref,
            "runtime_before": runtime,
            "owned": {
                key: fixture[key]
                for key in (
                    "run_id",
                    "tenant_id",
                    "product_id",
                    "project_id",
                    "session_id",
                )
                if key in fixture
            },
            "saved_before": None,
            "observations": [],
            "phase": "prepared",
            "restore_required": False,
        }
        self.save()
        private_json(
            self.directory / "v10-rollback-control.json",
            {
                **self.execution,
                "source_revision": fixture["source_revision"],
                "suite_id": self.environment["PRODUCT_SUITE_ID"],
            },
        )
        return deepcopy(self.record)

    def retain_observation(self, phase, runtime, saved, receipt):
        entry = {"phase": phase, "runtime": runtime, "saved": saved, "receipt": receipt}
        path = self.directory / (
            "v10-rollback-" + phase + "-" + uuid4().hex[:8] + ".json"
        )
        private_json(path, {**entry, "commands": self.commands})
        self.commands = []
        self.save(
            observations=[
                *self.record["observations"],
                {**entry, "reference": str(path)},
            ]
        )
        return str(path)

    def switch_phase(self, phase):
        try:
            return self.deploy(
                self.environment,
                self.record["candidate"],
                self.record["baseline"],
                phase,
                record=self.commands.append,
            )
        finally:
            # A failed kubectl invocation must retain diagnostics as well.
            path = self.directory / (
                "v10-commands-" + phase + "-" + uuid4().hex[:8] + ".json"
            )
            private_json(
                path,
                {
                    "phase": phase,
                    "execution": self.execution,
                    "commands": self.commands,
                },
            )
            self.save(command_refs=[*self.record.get("command_refs", []), str(path)])

    def disable(self):
        before = self.read_saved()
        self.save(saved_before=before, restore_required=True, phase="quiesce_started")
        receipt = self.switch_phase("quiesce")
        runtime = self.observe(
            self.session,
            self.record["candidate"],
            False,
            self.provider.binding["internal_invoke_url"],
        )
        saved = self.read_saved()
        if saved != before:
            raise AssertionError("Disabling admissions changed the saved Product")
        ref = self.retain_observation("quiesced", runtime, saved, receipt)
        self.save(phase="quiesced")
        return {"status": "disabled", "receipt_ref": ref}

    def restore(self):
        if not self.record or not self.record["restore_required"]:
            return
        if self.record["execution"] != self.execution:
            raise ValueError("V10 restoration belongs to another protected execution")
        qualified = self.qualify(self.record["runtime_before"])
        if qualified != tuple(
            self.record[key]
            for key in ("candidate", "candidate_ref", "baseline", "baseline_ref")
        ):
            raise ValueError("V10 restoration artifacts changed after qualification")
        self.save(phase="candidate_restore_started")
        receipt = self.switch_phase("candidate")
        runtime = self.observe(
            self.session,
            self.record["candidate"],
            True,
            self.provider.binding["internal_invoke_url"],
        )
        saved = self.read_saved()
        if saved != self.record["saved_before"]:
            raise AssertionError(
                "Candidate restoration did not retain Profile history and receipts"
            )
        self.retain_observation("restored", runtime, saved, receipt)
        self.save(restore_required=False, phase="restored")

    def rollback(self, disabled):
        if (
            not self.record["restore_required"]
            or self.record["phase"] != "quiesced"
            or disabled.get("status") != "disabled"
        ):
            raise ValueError("V10 rollback requires observed disabled admissions")
        try:
            self.save(phase="baseline_started")
            receipt = self.switch_phase("baseline")
            runtime = self.observe(
                self.session,
                self.record["baseline"],
                False,
                self.provider.binding["internal_invoke_url"],
            )
            saved = self.read_saved()
            if saved != self.record["saved_before"]:
                raise AssertionError(
                    "Compatible rollback changed Profile history or receipts"
                )
            self.retain_observation("baseline", runtime, saved, receipt)
            self.save(phase="baseline_verified")
        finally:
            self.restore()
        return deepcopy(self.record)


def restore_pending(provider, environment, directory):
    record = provider.state.document.get("release_recovery")
    if not record or not record.get("restore_required"):
        return
    rollback = ReleaseRollback(
        provider,
        environment,
        directory,
        read_saved=lambda: saved_product(provider, record["owned"]),
    )
    rollback.restore()
