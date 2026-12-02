"""Narrow Node engine upgrades bound to protected source and check-runtime pins.

Only an existing ``package.json`` minimum of ``>=MAJOR`` may advance to another
major. Dependencies, scripts, other manifest fields and every lock stay intact.
The separately pinned check image must verify its actual Node binary/version;
this comparison does not treat a provider's runtime claim as evidence.
"""

import json
import re
from hashlib import sha256
from pathlib import PurePosixPath

from l5_services.adapters.transform.ndjson import source_path
from l5_services.run_input import RecordRef


FIELDS = {
    "schema",
    "repository",
    "source_revision",
    "source_ref",
    "package_path",
    "baseline_package_sha256",
    "baseline_engine",
    "target_engine",
    "runtime_version",
    "runtime_image",
    "runtime_binary_sha256",
}
LOCKS = {
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
}


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def runtime_policy(policy):
    """Validate operator-owned metadata carried in the resolved test policy."""
    pins = policy.get("runtime_upgrade") if isinstance(policy, dict) else None
    if (
        not isinstance(pins, dict)
        or set(pins) != FIELDS
        or pins["schema"] != "node-engine-upgrade/v1"
        or not _matches(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", pins["repository"])
        or not _matches(r"[a-f0-9]{40}", pins["source_revision"])
        or not _matches(r"[a-f0-9]{64}", pins["baseline_package_sha256"])
        or not _matches(r"[a-f0-9]{64}", pins["runtime_binary_sha256"])
        or not _matches(r">=[1-9][0-9]{0,2}", pins["baseline_engine"])
        or not _matches(r">=[1-9][0-9]{0,2}", pins["target_engine"])
        or not _matches(
            r"[1-9][0-9]{0,2}\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)",
            pins["runtime_version"],
        )
        or not _matches(
            r"docker\.io/library/node@sha256:[a-f0-9]{64}", pins["runtime_image"]
        )
        or not _matches(r"sha256:[a-f0-9]{64}", policy.get("image_digest"))
        or not isinstance(policy.get("commands"), list)
        or any(
            not _matches(r"[a-f0-9]{64}", policy.get(key))
            for key in ("bundle_sha256", "lock_sha256")
        )
    ):
        raise ValueError("requested runtime artifact pin is unavailable")
    source = RecordRef.model_validate(pins["source_ref"])
    if (
        source.record_type != "repository_commit"
        or source.record_revision != pins["source_revision"]
    ):
        raise ValueError(
            "runtime source reference differs from the immutable recipe commit"
        )
    path = pins["package_path"]
    if (
        not isinstance(path, str)
        or source_path(path) != path
        or PurePosixPath(path).name != "package.json"
        or int(pins["baseline_engine"][2:]) >= int(pins["target_engine"][2:])
        or pins["runtime_version"].split(".")[0] != pins["target_engine"][2:]
        or not any(
            isinstance(command, dict)
            and command.get("cwd") == str(PurePosixPath(path).parent)
            for command in policy.get("commands", [])
        )
    ):
        raise ValueError(
            "runtime target, package path or check working directory differs"
        )
    return pins


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("runtime manifest repeats a JSON key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("runtime manifest has a non-JSON number")


def _manifest(files, path):
    contents = files.get(path)
    if not isinstance(contents, bytes) or not 0 < len(contents) <= 1024 * 1024:
        raise ValueError("runtime manifest is missing or oversized")
    try:
        document = json.loads(
            contents.decode("utf-8"),
            object_pairs_hook=_object,
            parse_constant=_invalid_constant,
        )
    except (UnicodeError, ValueError) as error:
        raise ValueError("runtime manifest is not unambiguous JSON") from error
    if not isinstance(document, dict) or not isinstance(document.get("engines"), dict):
        raise ValueError("runtime manifest engines are unavailable")
    return document


def validate_runtime_source(base_files, target, policy, sources):
    """Reject unsupported or stale selections before the native send."""
    pins = runtime_policy(policy)
    if (
        target
        != {"kind": "runtime", "name": "node", "version": pins["target_engine"][2:]}
        or not isinstance(sources, list)
        or len(sources) != 1
        or not isinstance(sources[0], dict)
        or sources != [pins["source_ref"]]
    ):
        raise ValueError("runtime upgrade differs from pinned source or target")
    baseline = _manifest(base_files, pins["package_path"])
    if (
        sha256(base_files[pins["package_path"]]).hexdigest()
        != pins["baseline_package_sha256"]
        or baseline["engines"].get("node") != pins["baseline_engine"]
    ):
        raise ValueError("runtime baseline differs from pinned package bytes")
    return pins, baseline


def compare_runtime_upgrade(base_files, candidate_files, target, policy, sources):
    pins, baseline = validate_runtime_source(base_files, target, policy, sources)
    path = pins["package_path"]
    candidate = _manifest(candidate_files, path)
    expected = {
        **baseline,
        "engines": {**baseline["engines"], "node": pins["target_engine"]},
    }
    if json.dumps(candidate, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError(
            "runtime manifest does not contain only the requested engine upgrade"
        )
    for name in base_files.keys() | candidate_files.keys():
        if name != path and PurePosixPath(name).name in LOCKS | {"package.json"}:
            if base_files.get(name) != candidate_files.get(name):
                raise ValueError(
                    "runtime upgrade changed an unrelated manifest or lock"
                )
    return {
        "target": target,
        "repository": pins["repository"],
        "source_revision": pins["source_revision"],
        "source_ref": dict(pins["source_ref"]),
        "package_path": path,
        "base_version": pins["baseline_engine"],
        "candidate_version": pins["target_engine"],
        "runtime_version": pins["runtime_version"],
        "runtime_image": pins["runtime_image"],
        "runtime_binary_sha256": pins["runtime_binary_sha256"],
        "check_image_digest": policy["image_digest"],
        "check_bundle_sha256": policy["bundle_sha256"],
        "check_lock_sha256": policy["lock_sha256"],
        "base_package_sha256": pins["baseline_package_sha256"],
        "candidate_package_sha256": sha256(candidate_files[path]).hexdigest(),
    }


def compare_upgrade(base_files, candidate_files, target, admission, sources):
    if isinstance(target, dict) and target.get("kind") == "runtime":
        return compare_runtime_upgrade(
            base_files,
            candidate_files,
            target,
            admission.get("transform_test_policy"),
            sources,
        )
    from l5_services.adapters.transform.dependency_oracle import (
        compare_dependency_upgrade,
    )

    return compare_dependency_upgrade(
        base_files, candidate_files, target, admission.get("transform_artifact_hashes")
    )
