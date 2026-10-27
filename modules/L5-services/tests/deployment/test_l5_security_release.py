"""Offline release checks; live selectors require an approved deployed target."""

import hashlib
import os
import json
import subprocess
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[4]
MODULE = ROOT / "modules/L5-services"
CONTRACTS = ROOT / "docs/l5-services/contracts/v1"


def build_wheel(tmp_path):
    result = subprocess.run(
        [str(MODULE / "scripts/build-package.sh"), str(tmp_path)],
        check=True, capture_output=True, text=True,
    )
    return Path(result.stdout.strip().splitlines()[-1])


def test_packaged_contracts_match_reviewed_sources_and_import_in_isolation(tmp_path):
    wheel = build_wheel(tmp_path)
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == wheel.with_suffix(".whl.sha256").read_text().split()[0]
    with zipfile.ZipFile(wheel) as archive:
        for source in CONTRACTS.iterdir():
            if source.suffix in {".json", ".tsv", ".md"}:
                assert archive.read(f"l5_services/contracts/v1/{source.name}") == source.read_bytes()
        assert "l5_services/workers/execution.py" in archive.namelist()
        assert "l5_services/installed_release_probe.py" in archive.namelist()
        assert "l5_services/recovery_probe.py" in archive.namelist()
        assert "l5_services/scope_probe.py" in archive.namelist()
        assert "l5_services/migrations/versions/l5_worker_repair.py" in archive.namelist()

    subprocess.run(
        ["uv", "run", "--no-project", "--python", "3.12", "--with", str(wheel),
         "python", "-I", "-c",
         "from importlib.resources import files; "
         "from l5_services.workers.execution import lambda_handler; "
         "from l5_services.installed_release_probe import InstalledFixture; "
         "from l5_services.recovery_probe import RecoveryFixture, verify_recovery; "
         "from l5_services.scope_probe import ScopeFixture, verify_effective_scope; "
         "assert files('l5_services').joinpath('migrations/versions/l5_worker_repair.py').is_file(); "
         "assert files('l5_services').joinpath('contracts/v1/schemas.json').is_file()"],
        check=True, cwd=tmp_path, capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": ""},
    )


def test_gateway_release_readback_rejects_mismatched_artifacts(tmp_path):
    wheel = build_wheel(tmp_path)
    other = build_wheel(tmp_path / "second")
    assert hashlib.sha256(wheel.read_bytes()).digest() == hashlib.sha256(other.read_bytes()).digest()
    expected = hashlib.sha256(wheel.read_bytes()).hexdigest()
    command = [
        "uv", "run", "--no-project", "--python", "3.12", "--with", str(wheel),
        "python", "-I", "-c",
        "import json; from pathlib import Path; "
        "from l5_services.release_identity import release_identity; "
        f"print(json.dumps(release_identity(Path({str(tmp_path)!r}))))",
    ]
    observed = subprocess.run(command, check=True, cwd=tmp_path, capture_output=True, text=True)
    assert json.loads(observed.stdout)["l5_wheel_sha256"] == expected
    assert json.loads(observed.stdout)["l5_schema_sha256"] == hashlib.sha256(
        (CONTRACTS / "schemas.json").read_bytes()
    ).hexdigest()
    wheel.with_suffix(".whl.sha256").write_text("0" * 64 + "  " + wheel.name + "\n")
    rejected = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert rejected.returncode != 0


def test_worker_archive_rejects_changed_wheel_and_contains_pinned_package(tmp_path):
    wheel = build_wheel(tmp_path)
    output = tmp_path / "workers"
    subprocess.run(
        [str(MODULE / "scripts/build-workers.sh"), str(wheel), str(output)],
        check=True, capture_output=True, text=True,
    )
    with zipfile.ZipFile(output / "l5-security-workers.zip") as archive:
        with zipfile.ZipFile(wheel) as package:
            assert archive.read("l5_services/contracts/v1/schemas.json") == package.read(
                "l5_services/contracts/v1/schemas.json"
            )
        assert "l5_services/workers/recovery.py" in archive.namelist()
        assert "boto3/__init__.py" in archive.namelist()
        assert "botocore/__init__.py" in archive.namelist()
        assert "asyncpg/__init__.py" in archive.namelist()
        assert archive.read(f"release/{wheel.name}") == wheel.read_bytes()
        assert json.loads(archive.read("release/wheel.json"))["wheel_sha256"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert hashlib.sha256((output / "l5-security-workers.zip").read_bytes()).hexdigest() == (
        output / "l5-security-workers.zip.sha256"
    ).read_text().split()[0]

    with wheel.open("ab") as artifact:
        artifact.write(b"tampered")
    for rejected_output in (tmp_path / "rejected", tmp_path / "rejected.zip"):
        rejected = subprocess.run(
            [str(MODULE / "scripts/build-workers.sh"), str(wheel), str(rejected_output)],
            capture_output=True, text=True,
        )
        assert rejected.returncode != 0
        assert not rejected_output.exists()


def test_worker_archive_executes_without_development_site_packages(tmp_path):
    wheel = build_wheel(tmp_path / "wheel")
    output = tmp_path / "workers.zip"
    subprocess.run(
        [str(MODULE / "scripts/build-workers.sh"), str(wheel), str(output)],
        check=True, capture_output=True, text=True,
    )
    extracted = tmp_path / "extracted"
    with zipfile.ZipFile(output) as archive:
        archive.extractall(extracted)
    script = """import asyncio
import sys
from pathlib import Path

archive_root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(archive_root))
from l5_services.workers.execution import ExecutionService

service = ExecutionService(None, None, None, None, None)
assert asyncio.run(service.execute({})) is False
import rfc8785
assert Path(rfc8785.__file__).is_relative_to(archive_root)
"""
    subprocess.run(
        ["uv", "run", "--no-project", "--python", "3.12", "python", "-I", "-S",
         "-c", script, str(extracted)],
        check=True, cwd=tmp_path, capture_output=True, text=True,
    )


def test_main_and_security_dependencies_survive_in_the_isolated_wheel(tmp_path):
    import tomllib

    configuration = tomllib.loads((MODULE / "pyproject.toml").read_text())
    assert configuration["build-system"]["requires"] == ["setuptools==84.2.1"]
    assert set(configuration["project"]["dependencies"]) >= {
        "asyncpg==0.30.0", "boto3==1.43.111", "rfc8785==0.1.4",
    }
    assert "contracts/v1/*.json" in configuration["tool"]["setuptools"]["package-data"]["l5_services"]

    wheel = build_wheel(tmp_path)
    with zipfile.ZipFile(wheel) as archive:
        metadata_file = next(name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
        metadata = archive.read(metadata_file).decode()
    assert "Requires-Dist: asyncpg==0.30.0" in metadata
    assert "Requires-Dist: boto3==1.43.111" in metadata
    assert "Requires-Dist: rfc8785==0.1.4" in metadata

    script = (
        "import boto3, asyncpg, rfc8785; "
        "from l5_services.scope_probe import ScopeFixture; "
        "from importlib.resources import files; "
        "assert files('l5_services').joinpath('contracts/v1/schemas.json').is_file()"
    )
    subprocess.run(
        ["uv", "run", "--no-project", "--python", "3.12", "--with", str(wheel),
         "python", "-I", "-c", script],
        check=True, cwd=tmp_path, capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": ""},
    )
