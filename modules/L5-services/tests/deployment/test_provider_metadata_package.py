"""Shared rules ship as real, independent private namespaces in built artifacts."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[4]
LIB = ROOT / "libs/python/adp-provider-metadata"
MODULE = ROOT / "modules/L5-services"
BOOTSTRAP = ROOT / "modules/domain-apps/superplane/workspace_bootstrap"


def run(*args, cwd, **kwargs):
    return subprocess.run(
        args, cwd=cwd, check=True, capture_output=True, text=True, **kwargs
    )


def verify_package(archive, prefix):
    expected = {
        p.name: p.read_bytes() for p in (LIB / "adp_provider_metadata").glob("*.py")
    }
    digests = json.loads(archive.read(prefix + "/_source.json"))
    assert set(digests) == set(expected)
    for name, payload in expected.items():
        item = archive.getinfo(prefix + "/" + name)
        assert not stat.S_ISLNK(item.external_attr >> 16)
        assert archive.read(item) == payload
        assert digests[name] == hashlib.sha256(payload).hexdigest()


def test_wheels_sdist_and_lambda_archive_import_without_checkout(tmp_path):
    built = run(
        "bash",
        str(MODULE / "scripts/build-package.sh"),
        str(tmp_path / "l5"),
        cwd=tmp_path,
    )
    wheel = Path(built.stdout.splitlines()[-1])
    workers = tmp_path / "workers.zip"
    run(
        "bash",
        str(MODULE / "scripts/build-workers.sh"),
        str(wheel),
        str(workers),
        cwd=tmp_path,
    )
    # Stage exactly the maintained source used by the Superplane image builder.
    staged = tmp_path / "bootstrap"
    shutil.copytree(
        BOOTSTRAP,
        staged,
        ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "build"),
    )
    run(
        sys.executable,
        str(LIB / "stage.py"),
        str(staged / "superplane_bootstrap/_provider_metadata"),
        cwd=tmp_path,
    )
    run(
        "uv",
        "build",
        "--sdist",
        "--out-dir",
        str(tmp_path / "sdist"),
        str(staged),
        cwd=tmp_path,
    )
    (sdist,) = (tmp_path / "sdist").glob("*.tar.gz")
    # Rebuild from the extracted distribution outside Git, with no source link.
    run(
        "uv",
        "build",
        "--wheel",
        "--out-dir",
        str(tmp_path / "bootstrap-wheel"),
        str(sdist),
        cwd=tmp_path,
    )
    (bootstrap_wheel,) = (tmp_path / "bootstrap-wheel").glob("*.whl")
    for artifact, prefix in (
        (wheel, "l5_services"),
        (workers, "l5_services"),
        (bootstrap_wheel, "superplane_bootstrap"),
    ):
        with zipfile.ZipFile(artifact) as archive:
            verify_package(archive, prefix + "/_provider_metadata")
    # Ordinary installed wheels in an empty environment, not an editable install
    # or a test-only sys.path pointing back into the repository.
    venv = tmp_path / "venv"
    run("uv", "venv", "--python", "3.12", str(venv), cwd=tmp_path)
    python = venv / "bin/python"
    run(
        "uv",
        "pip",
        "install",
        "--python",
        str(python),
        str(wheel),
        str(bootstrap_wheel),
        cwd=tmp_path,
    )
    smoke = """
from pathlib import Path
import sys
from l5_services.adapters.transform.pod_isolation import validate_pod_labels
from l5_services.workers.execution import AuthorityRevoked
from l5_services._provider_metadata.kubernetes import AdmittedNode
from superplane_bootstrap.tenant_authorization import _service_owned_entry
import l5_services._provider_metadata.kubernetes as pod_rules
import superplane_bootstrap._provider_metadata.eks as eks_rules
for module in (pod_rules, eks_rules):
    assert Path(module.__file__).is_relative_to(sys.prefix)
    assert not Path(module.__file__).is_symlink()
labels = {"adp.dev/owner": "work"}
pod = {"metadata": {"labels": dict(labels)}, "spec": {"nodeName": "pinned"}}
node = AdmittedNode("pinned", "00000000-0000-0000-0000-000000000001", (("topology.kubernetes.io/zone", "zone-a"),))
pod["metadata"]["labels"]["topology.kubernetes.io/zone"] = "zone-a"
assert validate_pod_labels(pod, labels, node=node) == pod["metadata"]["labels"]
pod["metadata"]["labels"]["eks.amazonaws.com/unknown"] = "provider"
try:
    validate_pod_labels(pod, labels, node=node)
except AuthorityRevoked:
    pass
else:
    raise AssertionError("unknown provider prefix was accepted")
def no_read(*args):
    raise AssertionError("unrecognized identity must not trigger IAM")
assert not _service_owned_entry(no_read, {"principalArn": "arn:aws:iam::000000000001:role/AWSLookalike"}, [], "arn:aws:eks:us-east-1:000000000001:cluster/example")
"""
    env = {
        **os.environ,
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
    }
    run(str(python), "-I", "-c", smoke, cwd=tmp_path, env=env)
    # Development also uses normal setuptools import mappings from an isolated
    # interpreter, without source links or a PYTHONPATH escape hatch.
    run(
        "uv",
        "pip",
        "install",
        "--python",
        str(python),
        "--no-deps",
        "--reinstall",
        "-e",
        str(MODULE),
        "-e",
        str(BOOTSTRAP),
        cwd=tmp_path,
    )
    editable_smoke = f"""
from pathlib import Path
import l5_services._provider_metadata.kubernetes as pod_rules
import superplane_bootstrap._provider_metadata.eks as eks_rules
from l5_services.adapters.transform.pod_isolation import validate_pod_labels
from superplane_bootstrap.tenant_authorization import eks_tenant_principals
for module in (pod_rules, eks_rules):
    assert Path(module.__file__).parent == Path({str(LIB / "adp_provider_metadata")!r})
    assert not Path(module.__file__).is_symlink()
"""
    run(str(python), "-I", "-c", editable_smoke, cwd=tmp_path, env=env)


@pytest.mark.parametrize("fault", ["divergent-copy", "foreign-link"])
def test_staging_refuses_unreviewed_provider_implementation(tmp_path, fault):
    target = tmp_path / "private"
    if fault == "foreign-link":
        other = tmp_path / "unreviewed"
        other.mkdir()
        target.symlink_to(other, target_is_directory=True)
    else:
        shutil.copytree(LIB / "adp_provider_metadata", target)
        (target / "eks.py").write_text("# unreviewed replacement\n")
    result = subprocess.run(
        [sys.executable, str(LIB / "stage.py"), str(target)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "differs from canonical source" in result.stderr


@pytest.mark.parametrize(
    "module,prefix", [(MODULE, "l5_services"), (BOOTSTRAP, "superplane_bootstrap")]
)
def test_direct_source_distributions_contain_the_canonical_rules(
    tmp_path, module, prefix
):
    source = tmp_path / "source"
    local_module = source / module.relative_to(ROOT)
    shutil.copytree(
        module,
        local_module,
        ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "build", "dist"),
    )
    shutil.copytree(
        LIB,
        source / LIB.relative_to(ROOT),
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    original_files = {p.relative_to(source) for p in source.rglob("*.py")}
    run(
        "uv",
        "build",
        "--sdist",
        "--out-dir",
        str(tmp_path / "sdist"),
        str(local_module),
        cwd=tmp_path,
    )
    (sdist,) = (tmp_path / "sdist").glob("*.tar.gz")
    run(
        "uv",
        "build",
        "--wheel",
        "--out-dir",
        str(tmp_path / "wheels"),
        str(sdist),
        cwd=tmp_path,
    )
    (wheel,) = (tmp_path / "wheels").glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        verify_package(archive, prefix + "/_provider_metadata")
    assert {p.relative_to(source) for p in source.rglob("*.py")} == original_files
