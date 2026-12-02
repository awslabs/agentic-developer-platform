"""Apply only the reviewed dependency update to an already maintained runtime.

The full installer also calls install_ray: pip's global environment does not
cover Ray's private runtime-env agent packages. Neither path uses a solver.
"""

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

ALLOWED = {
    "gitpython": {"3.1.59", "3.1.60", "3.1.62", "3.2.1"},
    "aiohttp": {"3.14.3", "3.14.5"},
    "msgpack": {"1.2.1", "1.2.3"},
    "pyasn1": {"0.6.4", "0.6.5"},
    "yarl": {"1.24.2", "1.24.5", "1.25.1"},
    "pip": {"26.2.2", "26.3"},
    "virtualenv": {"21.7.13+adp1", "21.7.13+adp2"},
}
RAY = Path(
    "/usr/local/lib/python3.10/site-packages/ray/_private/runtime_env/agent/thirdparty_files"
)


def normalized(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def versions():
    return {normalized(d.metadata["Name"]): d.version for d in metadata.distributions()}


def install_wheels(root, wheels, *options):
    for wheel in wheels:
        path = root / "wheels" / wheel["filename"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == wheel["sha256"]
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-index",
            "--no-deps",
            "--no-cache-dir",
            *options,
            *[str(root / "wheels" / w["filename"]) for w in wheels],
        ],
        check=True,
    )


def install_ray(root, wheel_lock):
    assert RAY.is_dir() and not RAY.is_symlink()
    names = {"aiohttp", "yarl"}
    wheels = [w for w in wheel_lock if normalized(w["name"]) in names]
    assert {normalized(w["name"]) for w in wheels} == names and len(wheels) == 2
    before = sorted(
        (normalized(d.metadata["Name"]), d.version)
        for d in metadata.distributions(path=[str(RAY)])
    )
    for name in names:
        observed = {v for n, v in before if n == name}
        allowed = ALLOWED[name] | ({"3.14.1"} if name == "aiohttp" else set())
        assert observed and observed <= allowed, (name, observed)
    # --target --upgrade alone retains old dist-info directories. Stage the
    # verified wheels, then replace just these two packages and their metadata.
    with tempfile.TemporaryDirectory(prefix="ray-dependencies-") as tmp:
        stage = Path(tmp)
        install_wheels(root, wheels, "--target", tmp)
        for path in RAY.iterdir():
            if path.name in names or any(
                path.name.startswith(name + "-") and path.name.endswith(".dist-info")
                for name in names
            ):
                assert path.is_dir() and not path.is_symlink(), path
                shutil.rmtree(path)
        for path in stage.iterdir():
            assert path.name in names or any(
                path.name == w["filename"].split("-cp310-")[0] + ".dist-info"
                for w in wheels
            ), path
            shutil.copytree(path, RAY / path.name)
    after = sorted(
        (normalized(d.metadata["Name"]), d.version)
        for d in metadata.distributions(path=[str(RAY)])
    )
    assert [(n, v) for n, v in before if n not in names] == [
        (n, v) for n, v in after if n not in names
    ]
    assert [(n, v) for n, v in after if n in names] == sorted(
        (normalized(w["name"]), w["version"]) for w in wheels
    )
    out = Path("/opt/adp-security/high-maintenance")
    out.mkdir(parents=True, exist_ok=True)
    (out / "ray-dependencies.json").write_text(
        json.dumps(
            {
                "path": str(RAY),
                "before": before,
                "after": after,
                "unrelated_distributions_unchanged": True,
            },
            indent=2,
        )
        + "\n"
    )


def main():
    if not __debug__:
        raise RuntimeError("Maintenance requires assertions")
    assert sys.prefix == "/usr/local" and sys.version_info[:3] == (3, 10, 22)
    assert metadata.version("skypilot") == "0.12.3"
    root = Path(sys.argv[1])
    lock = json.loads((root / "maintenance/wheel-lock.json").read_text())
    lock += json.loads((root / "maintenance/seed-wheel-lock.json").read_text())
    wheels = [w for w in lock if normalized(w["name"]) in ALLOWED]
    assert len(wheels) == len(ALLOWED)
    assert {normalized(w["name"]) for w in wheels} == set(ALLOWED)
    before = versions()
    for name, allowed in ALLOWED.items():
        assert before[name] in allowed, (name, before[name])
    install_wheels(root, wheels, "--force-reinstall")
    after = versions()
    assert {k: v for k, v in before.items() if k not in ALLOWED} == {
        k: v for k, v in after.items() if k not in ALLOWED
    }, "An unrelated distribution changed"
    for wheel in wheels:
        assert after[normalized(wheel["name"])] == wheel["version"]
    subprocess.run([sys.executable, "-m", "pip", "check"], check=True)
    install_ray(root, lock)
    requirements = Path("/opt/adp-security/requirements-security.txt")
    text = requirements.read_text()
    for w in wheels:
        pattern = rf"^{re.escape(w['name'])}==\S+$"
        assert len(re.findall(pattern, text, re.M | re.I)) <= 1
        if re.search(pattern, text, re.M | re.I):
            text = re.sub(
                pattern, f"{w['name']}=={w['version']}", text, flags=re.M | re.I
            )
        else:
            text = text.rstrip() + f"\n{w['name']}=={w['version']}\n"
    requirements.write_text(text)
    out = Path("/opt/adp-security/high-maintenance")
    for name in (
        "wheel-lock.json",
        "seed-wheel-lock.json",
        "seed-source-lock.json",
        "seed-receipt.json",
        "install_dependencies.py",
        "verify_dependencies.py",
        "verify_runtime.py",
    ):
        shutil.copyfile(root / "maintenance" / name, out / name)
    (out / "dependencies-installation.json").write_text(
        json.dumps(
            {
                "before_versions": {n: before[n] for n in ALLOWED},
                "after_versions": {n: after[n] for n in ALLOWED},
                "unrelated_distributions_unchanged": True,
                "stdlib_and_os_unchanged": True,
            },
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    main()
