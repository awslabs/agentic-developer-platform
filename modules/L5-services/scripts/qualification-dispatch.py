#!/usr/bin/env python3
"""Select private release fixtures and require a concrete service driver before native work."""

import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = Path(__file__).resolve().parent
SERVICES = {"security", "devops", "finops", "transform", "well_architected"}
MAX_FIXTURE_BYTES = 262144


def service_name(value):
    service = value.replace("-", "_")
    if service not in SERVICES:
        raise ValueError("Unknown L5 qualification service")
    return service


def check_driver(service, scripts=SCRIPTS):
    service = service_name(service)
    if service == "security":
        names = ("qualify-security-readbacks.py", "emit-security-qualification.py")
    else:
        names = (f"qualify-{service.replace('_', '-')}-release.py",
                 f"emit-{service.replace('_', '-')}-qualification.py")
    for name in names:
        path = scripts / name
        if path.is_symlink() or not path.is_file() or not path.stat().st_mode & stat.S_IXUSR:
            raise ValueError(f"Missing executable native qualification driver: {name}")
    return names


def materialize(service, source_sha, fixture_json, runner_temp, github_env):
    service = service_name(service)
    if not re.fullmatch(r"[a-f0-9]{40}", source_sha):
        raise ValueError("Select a reviewed source revision")
    content = fixture_json.encode("utf-8")
    if not content or len(content) > MAX_FIXTURE_BYTES:
        raise ValueError("Private qualification fixture is missing or exceeds its bound")
    try:
        fixture = json.loads(content)
    except (ValueError, UnicodeError) as error:
        raise ValueError("Private qualification fixture must be JSON") from error
    if not isinstance(fixture, dict):
        raise TypeError("Private qualification fixture must be a JSON object")
    references = [fixture.get("source_sha")]
    for field in ("authorization", "release"):
        value = fixture.get(field)
        if isinstance(value, dict):
            references.extend((value.get("source_sha"), value.get("worker") if field == "release" else None))
    pinned = [reference for reference in references if reference is not None]
    if not pinned or any(reference != source_sha for reference in pinned):
        raise ValueError("Private qualification fixture belongs to another source revision")
    base = Path(runner_temp)
    if not base.is_absolute() or base.resolve(strict=True).is_relative_to(ROOT):
        raise ValueError("Private fixture directory must be outside the checkout")
    parent = base / "l5-services-qualification"
    parent.mkdir(mode=0o700, exist_ok=True)
    if parent.is_symlink() or parent.stat().st_mode & 0o077 or parent.resolve().is_relative_to(ROOT):
        raise ValueError("Private fixture directory has unsafe permissions")
    directory = parent / service
    directory.mkdir(mode=0o700, exist_ok=True)
    if (directory.is_symlink() or directory.stat().st_mode & 0o077
            or directory.resolve().is_relative_to(ROOT)):
        raise ValueError("Private fixture directory has unsafe permissions")
    evidence = directory / "evidence"
    evidence.mkdir(mode=0o700, exist_ok=True)
    if evidence.is_symlink() or evidence.stat().st_mode & 0o077:
        raise ValueError("Private evidence directory has unsafe permissions")
    path = directory / "fixture.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(content)
    with open(github_env, "a", encoding="utf-8") as output:
        output.write(f"PRIVATE_FIXTURE={path}\nPRIVATE_EVIDENCE_DIR={evidence}\n"
                     f"L5_FIXTURE_DIGEST={hashlib.sha256(content).hexdigest()}\n")
    return path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "check-driver"))
    parser.add_argument("service")
    arguments = parser.parse_args()
    if arguments.action == "check-driver":
        check_driver(arguments.service)
    else:
        materialize(arguments.service, os.environ["SOURCE_SHA"], os.environ.get("PRIVATE_FIXTURE_JSON", ""),
                    os.environ["RUNNER_TEMP"], os.environ["GITHUB_ENV"])


if __name__ == "__main__":
    main()
