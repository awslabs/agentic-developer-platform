"""Exercise installed package verification with a local fixture transport."""

import json
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from releases import worker_package


ROOT = Path(__file__).resolve().parents[5]


@pytest.fixture
def package(tmp_path):
    source = tmp_path / "source"
    for origin, destination in (
        ("modules/agent-factory/rules/personas", "agent-factory/personas"),
        ("modules/agent-factory/skills", "agent-factory/skills"),
        (worker_package.PACKAGE, "domain-apps/superplane/agent"),
    ):
        shutil.copytree(ROOT / origin, source / destination)
    installed = tmp_path / "app"
    subprocess.run(
        [
            "bash",
            str(ROOT / "modules/agent-factory/agent-worker-image/stage-personas.sh"),
            str(source),
            str(installed),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    expected = worker_package.expected_package(lambda path: (ROOT / path).read_bytes())
    calls = []

    def transport(args, **kwargs):
        calls.append(args)
        assert args[:3] == ["docker", "run", "--rm"]
        assert "--network=none" in args and "--read-only" in args
        assert "--user=65534:65534" in args
        script = args[args.index("-c") + 1].replace(
            'Path("/app")', f"Path({str(installed)!r})"
        )
        return subprocess.run([sys.executable, "-I", "-c", script, args[-1]], **kwargs)

    return installed, expected, transport, calls


def test_verified_installed_manifest_and_helper_are_bound_to_image(package):
    _, expected, transport, calls = package
    image = "worker@sha256:" + "a" * 64
    observed = worker_package.verify_image(image, expected, transport)
    assert observed == {"image": image, **expected, "helper_verified": True}
    assert image in calls[0]


@pytest.mark.parametrize("failure", ["core-only", "missing", "changed"])
def test_core_or_changed_installed_package_is_refused(package, failure):
    installed, expected, transport, _ = package
    if failure == "core-only":
        shutil.rmtree(installed / "skills/skypilot")
    elif failure == "missing":
        (installed / "personas/superplane-operator.md").unlink()
    else:
        (installed / "skills/skypilot/scripts/capacity_task.py").write_text("changed")
    with pytest.raises(subprocess.CalledProcessError):
        worker_package.verify_image("worker@sha256:" + "a" * 64, expected, transport)


def test_manifest_cannot_escape_the_installed_asset_roots():
    with pytest.raises(ValueError, match="Invalid Superplane package"):
        worker_package.expected_package(
            lambda _: json.dumps(
                {"python_dependencies": [], "assets": ["skills/../../secret"]}
            ).encode()
        )


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("valid", [False, True])
def test_shared_publisher_checks_selected_package_before_publish_or_reuse(
    package, existing, valid
):
    installed, _, _, _ = package
    spec = importlib.util.spec_from_file_location(
        "publication_fixture",
        ROOT / "platform/scripts/tests/test_shared_image_publication.py",
    )
    fixtures = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixtures)
    fixture = fixtures.ReleaseTests()
    fixture.setUp()
    (fixture.bin / "python3").symlink_to(sys.executable)
    try:
        repository = fixture.root / "repo"
        helper = (
            repository / "modules/domain-apps/superplane/releases/worker_package.py"
        )
        helper.parent.mkdir(parents=True)
        shutil.copyfile(
            ROOT / "modules/domain-apps/superplane/releases/worker_package.py", helper
        )
        shutil.copytree(
            ROOT / worker_package.PACKAGE, repository / worker_package.PACKAGE
        )
        if not valid:
            (installed / "skills/skypilot/scripts/capacity_task.py").unlink()
        docker = fixture.bin / "docker"
        stub = docker.read_text()
        stub = stub.replace(
            " if args[0]=='run': sys.exit(int(os.environ.get('SELFCHECK_STATUS','0')))",
            " if args[0]=='run' and '-c' in args:\n"
            "  import subprocess\n"
            f"  script=args[args.index('-c')+1].replace('Path(\"/app\")', {f'Path({str(installed)!r})'!r})\n"
            "  sys.exit(subprocess.run([sys.executable, '-I', '-c', script, args[-1]]).returncode)\n"
            " if args[0]=='run': sys.exit(int(os.environ.get('SELFCHECK_STATUS','0')))",
        )
        docker.write_text(stub)
        result, records = fixture.run_script(
            "publish-shared-image.sh",
            SUPERPLANE_DOMAIN_ASSETS="true",
            MISSING_IMAGE="false" if existing else "true",
        )
        calls = [json.loads(record) for record in records]
        assert (result.returncode == 0) is valid, result.stderr
        checks = [
            call for call in calls if call[:2] == ["docker", "run"] and "-c" in call
        ]
        assert len(checks) == 1
        assert "--network=none" in checks[0]
        pushes = [call for call in calls if call[:2] == ["docker", "push"]]
        assert len(pushes) == int(valid and not existing)
        if not existing:
            builds = [call for call in calls if call[:2] == ["docker", "build"]]
            assert "DOMAIN_ASSETS=superplane-assets" in builds[-1]
            assert "superplane-assets=modules/domain-apps/superplane" in builds[-1]
        else:
            assert not any(call[:2] == ["docker", "build"] for call in calls)
    finally:
        fixture.doCleanups()
