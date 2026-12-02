import copy
import json

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
)

from installation.config import LABEL, Refusal, digest, validate
from installation.manifests import render
from installation.nebius_connection import (
    ANNOTATION,
    MOUNT,
    NAME,
    credential_file,
    install,
    plan,
    project,
)


SELECTED = {
    "credential_id": "11111111-1111-4111-8111-111111111111",
    "tenant_id": "tenant-abcdefgh1234",
    "project_id": "project-abcdefgh1234",
}


def test_normal_installer_preserves_one_backend_only_projection(environment, release):
    environment["nebius_connection"] = SELECTED
    validate(environment, release)
    docs = render(environment, release)
    sky = next(
        d
        for d in docs
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "skypilot-api"
    )
    pod = sky["spec"]["template"]["spec"]
    volume = next(v for v in pod["volumes"] if v["name"] == NAME)
    assert volume["secret"]["defaultMode"] == 0o440
    assert {i["path"] for i in volume["secret"]["items"]} == {
        "credentials.json",
        "NEBIUS_TENANT_ID.txt",
    }
    for d in docs:
        if d["kind"] != "Deployment":
            continue
        for c in d["spec"]["template"]["spec"]["containers"]:
            mounts = [m for m in c.get("volumeMounts", []) if m["name"] == NAME]
            assert bool(mounts) == (d is sky and c["name"] == "skypilot-api")
            if mounts:
                assert mounts == [{"name": NAME, "mountPath": MOUNT, "readOnly": True}]
    before = copy.deepcopy(docs)
    project(environment, docs)
    assert docs == before
    assert not any(
        d["kind"] == "Secret" and d["metadata"]["name"] == NAME for d in docs
    )


@pytest.fixture
def credentials(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    doc = {
        "subject-credentials": {
            "type": "JWT",
            "alg": "RS256",
            "iss": "serviceaccount-abcdefgh1234",
            "sub": "serviceaccount-abcdefgh1234",
            "kid": "publickey-abcdefgh1234",
            "private-key": key.private_bytes(
                Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
            ).decode(),
        }
    }
    path = tmp_path / "private.json"
    path.write_text(json.dumps(doc))
    path.chmod(0o600)
    return path


def test_real_rsa_key_and_native_unlinked_fd_are_supported(credentials):
    raw = credentials.read_text()
    assert credential_file(credentials) == raw
    with credentials.open() as handle:
        credentials.unlink()
        assert credential_file(f"/proc/self/fd/{handle.fileno()}") == raw


def test_world_readable_key_is_refused(credentials):
    credentials.chmod(0o644)
    with pytest.raises(Refusal):
        credential_file(credentials)


@pytest.mark.parametrize("mutation", ["s3", "mismatch", "bad-key", "alg"])
def test_compute_credential_type_is_checked(credentials, mutation):
    value = json.loads(credentials.read_text())
    if mutation == "s3":
        value = {"access_key_id": "example", "secret_access_key": "example"}
    elif mutation == "mismatch":
        value["subject-credentials"]["sub"] = "serviceaccount-other12345"
    elif mutation == "bad-key":
        value["subject-credentials"]["private-key"] = "not a PEM key"
    else:
        value["subject-credentials"]["alg"] = "HS256"
    credentials.write_text(json.dumps(value))
    with pytest.raises(Refusal):
        credential_file(credentials)


class Kube:
    namespace = "skypilot"

    def __init__(self, docs):
        self.docs = {
            (d["kind"].lower(), d["metadata"]["name"]): copy.deepcopy(d) for d in docs
        }
        self.calls = []
        for d in self.docs.values():
            d["metadata"].update(
                uid=d["metadata"]["name"] + "-uid", resourceVersion="1"
            )

    def read(self, kind, name):
        return copy.deepcopy(self.docs.get((kind, name)))

    def target(self):
        return {"endpoint": "https://example.invalid", "ca_sha256": "a" * 64}

    def call(self, *args, body=None):
        self.calls.append((args, copy.deepcopy(body)))
        if body:
            self.docs[(body["kind"].lower(), body["metadata"]["name"])] = copy.deepcopy(
                body
            )
        return "configured"


def test_saved_plan_holds_no_secret_and_installs_standard_files(
    environment, release, credentials
):
    kube = Kube(render(environment, release))
    saved = plan(kube, SELECTED)
    raw = credential_file(credentials)
    assert "PRIVATE KEY" not in json.dumps(saved)
    install(kube, saved, raw)
    secret = kube.docs[("secret", NAME)]
    assert secret["stringData"] == {
        "credentials.json": raw,
        "NEBIUS_TENANT_ID.txt": SELECTED["tenant_id"] + "\n",
    }
    assert all(raw not in json.dumps(args) for args, _ in kube.calls)
    assert secret["metadata"]["annotations"][ANNOTATION] == digest(SELECTED)
    assert all(args[0] in {"create", "replace"} for args, _ in kube.calls)


def test_changed_deployment_refuses_before_any_secret_write(
    environment, release, credentials
):
    kube = Kube(render(environment, release))
    saved = plan(kube, SELECTED)
    kube.docs[("deployment", "skypilot-api")]["metadata"]["resourceVersion"] = "2"
    with pytest.raises(Refusal):
        install(kube, saved, credential_file(credentials))
    assert not kube.calls


def test_second_connection_and_foreign_secret_cannot_be_adopted(environment, release):
    kube = Kube(render(environment, release))
    saved = plan(kube, SELECTED)
    for annotations, owner in [
        ({ANNOTATION: "different"}, saved["installation_id"]),
        ({ANNOTATION: digest(SELECTED)}, "foreign"),
    ]:
        kube.docs[("secret", NAME)] = {
            "metadata": {
                "uid": "s",
                "resourceVersion": "1",
                "labels": {LABEL: owner},
                "annotations": annotations,
            },
            "data": {"credentials.json": "do-not-persist"},
        }
        with pytest.raises(Refusal):
            plan(kube, SELECTED)


def test_same_reference_cannot_silently_rotate_cached_key(
    environment, release, credentials
):
    import base64

    kube = Kube(render(environment, release))
    saved = plan(kube, SELECTED)
    kube.docs[("secret", NAME)] = {
        "metadata": {
            "uid": "secret-uid",
            "resourceVersion": "1",
            "labels": {LABEL: saved["installation_id"]},
            "annotations": {ANNOTATION: digest(SELECTED)},
        },
        "data": {"credentials.json": base64.b64encode(b"different-key").decode()},
    }
    saved = plan(kube, SELECTED)
    with pytest.raises(Refusal, match="rotation rollout"):
        install(kube, saved, credential_file(credentials))
    assert kube.calls == []


def test_cli_native_file_input_persists_environment_without_printing_key(
    environment, release, credentials, tmp_path, monkeypatch, capsys
):
    from installation import nebius_connection as setup

    kube = Kube(render(environment, release))
    monkeypatch.setattr(setup, "Kubernetes", lambda *args: kube)
    env_path, selected_path, plan_path = (
        tmp_path / p for p in ("environment.json", "connection.json", "plan.json")
    )
    env_path.write_text(json.dumps(environment))
    selected_path.write_text(json.dumps(SELECTED))
    args = [
        "--kubeconfig",
        "explicit-kubeconfig",
        "--connection",
        str(selected_path),
        "--environment",
        str(env_path),
        "--plan",
        str(plan_path),
    ]
    assert setup.main(args) == 0
    planned = json.loads(capsys.readouterr().out)
    monkeypatch.setenv("ADP_CREDENTIAL_FILE", str(credentials))
    assert (
        setup.main(args + ["--apply", "--approved-plan-sha256", planned["plan_sha256"]])
        == 0
    )
    output = capsys.readouterr().out
    assert json.loads(output)["status"] == "projected"
    assert "PRIVATE KEY" not in output
    assert json.loads(env_path.read_text())["nebius_connection"] == SELECTED
    assert "PRIVATE KEY" not in plan_path.read_text()


def test_cli_known_refusal_is_actionable_without_tool_output(tmp_path, capsys):
    from installation.nebius_connection import main

    path = tmp_path / "invalid.json"
    path.write_text("{}")
    assert (
        main(
            [
                "--kubeconfig",
                "unused",
                "--connection",
                str(path),
                "--environment",
                str(path),
                "--plan",
                str(tmp_path / "plan.json"),
            ]
        )
        == 2
    )
    assert (
        json.loads(capsys.readouterr().out)["message"]
        == "Nebius connection requires one credential ID, tenant and project"
    )
