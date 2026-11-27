"""Offline regression for the actual wheel SkyPilot sends to cluster nodes.

Run inside the qualified image with a disposable HOME. No server plugin paths,
credentials, cloud calls or installed top-level cleanup helper may satisfy the
remote import. Third-party dependencies are reused in an isolated import tree.
"""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile


def main():
    from sky.backends import wheel_utils

    # Exercise the native wheel builder offline with the image's qualified
    # setuptools/wheel instead of fetching a new build environment from PyPI.
    os.environ["PIP_NO_BUILD_ISOLATION"] = "0"
    os.environ["PIP_NO_INDEX"] = "1"
    wheel_dir, wheel_hash = wheel_utils.build_sky_wheel()
    wheel = next(wheel_dir.glob("*.whl"))
    provider = "sky/provision/nebius/"
    names = [
        provider + name for name in ("instance.py", "utils.py", "adp_nebius_cleanup.py")
    ]
    names += [
        "sky/provision/aws/instance.py",
        "sky/provision/aws/adp_fallback_cleanup.py",
    ]
    package = wheel_utils.SKY_PACKAGE_PATH
    with zipfile.ZipFile(wheel) as archive:
        for name in names:
            assert archive.read(name) == (package.parent / name).read_bytes(), name

    with tempfile.TemporaryDirectory(prefix="nebius-remote-wheel-") as temporary:
        remote = Path(temporary) / "site-packages"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-index",
                "--no-deps",
                "--no-compile",
                "--target",
                str(remote),
                str(wheel),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        # Share only dependencies, not the server's sky package, top-level ADP
        # helper or .pth/plugin configuration. -I -S below disables all ambient
        # user/site paths, including PYTHONPATH and site initialization.
        for dependency in package.parent.iterdir():
            if (
                dependency.name.startswith(("sky", "adp"))
                or dependency.suffix == ".pth"
                or dependency.name == "__pycache__"
                or (remote / dependency.name).exists()
            ):
                continue
            (remote / dependency.name).symlink_to(dependency)
        program = """
import importlib.util, pathlib, sys
remote = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(remote))
assert importlib.util.find_spec('adp_nebius_cleanup') is None
from sky.provision.nebius import instance, utils, adp_nebius_cleanup
from sky.provision.aws import adp_fallback_cleanup
assert pathlib.Path(adp_fallback_cleanup.__file__).is_relative_to(remote)
assert adp_fallback_cleanup.NATIVE_SECURITY_GROUPS is True
for module in (instance, utils, adp_nebius_cleanup):
    assert pathlib.Path(module.__file__).is_relative_to(remote)
assert instance._adp_cleanup is adp_nebius_cleanup
assert callable(utils.delete_security_group)
assert not adp_nebius_cleanup.is_not_found(RuntimeError('NOT_FOUND'))
"""
        command = [sys.executable, "-I", "-S", "-c", program, str(remote)]
        environment = {**os.environ, "HOME": temporary}
        subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            cwd=temporary,
            env=environment,
        )
        # Demonstrate that the old missing-file defect is detected even though
        # the API server's complete site-packages remains on the same disk.
        helper = remote / provider / "adp_nebius_cleanup.py"
        helper.unlink()
        failed = subprocess.run(
            command, capture_output=True, text=True, cwd=temporary, env=environment
        )
        assert failed.returncode != 0 and "adp_nebius_cleanup" in failed.stderr

    print(
        json.dumps(
            {
                "remote_wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "native_wheel_hash": wheel_hash,
                "packaged_files": names,
                "isolated_remote_import": "passed",
                "missing_helper_negative_control": "passed",
                "provider_operations": 0,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
