"""Bounded retained preparation evidence; never an absence claim about AWS."""

import hashlib
import json
import os
import re
import stat
from pathlib import Path


def snapshot(directory):
    directory = Path(directory)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("retained preparation root ownership differs")
    entries = {}
    total = 0
    for path in sorted(directory.rglob("*")):
        info = path.lstat()
        name = str(path.relative_to(directory))
        if len(entries) >= 2048 or info.st_uid != os.getuid():
            raise ValueError("retained preparation ownership or size differs")
        if stat.S_ISDIR(info.st_mode):
            entries[name] = {"kind": "directory"}
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            total += info.st_size
            if total > 32 << 20:
                raise ValueError("retained preparation exceeds inspection bound")
            entries[name] = {
                "kind": "file",
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        else:
            raise ValueError("retained preparation contains an unsafe entry")
    return entries


def verify_pre_init(entries, source):
    """Exact source, one variables file, empty review, no initialized backend/plan."""
    source = Path(source)
    expected = {}
    files = [
        p
        for p in source.iterdir()
        if p.is_file()
        and (p.suffix in {".tf", ".json"} or p.name == ".terraform.lock.hcl")
    ]
    files += [
        p
        for p in (source / "scripts").rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    ]
    for path in files:
        expected["module/" + str(path.relative_to(source))] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
    if (
        not expected
        or entries.get("review") != {"kind": "directory"}
        or entries.get("workspace.tfvars.json", {}).get("kind") != "file"
    ):
        raise ValueError("initial preparation boundary unavailable")
    for name, entry in entries.items():
        if name in {".aws", ".aws/cli", ".aws/cli/cache", ".terraform.d"} and entry == {
            "kind": "directory"
        }:
            continue
        if (
            name
            in {
                ".aws/cli/cache/session.db",
                ".terraform.d/checkpoint_cache",
                ".terraform.d/checkpoint_signature",
            }
            and entry.get("kind") == "file"
        ):
            continue
        if name in {"module", "review", "workspace.tfvars.json"}:
            continue
        if name in expected:
            if entry != {"kind": "file", "sha256": expected[name]}:
                raise ValueError("retained module source differs")
        elif (
            name == "module/scripts" or name.startswith("module/scripts/")
        ) and entry == {"kind": "directory"}:
            continue
        elif (
            name.startswith("module/scripts/")
            and "/__pycache__/" in name
            and name.endswith(".pyc")
        ):
            continue
        else:
            raise ValueError("planning/backend output prevents pre-init recovery")
    if any(
        entries.get(name) != {"kind": "file", "sha256": value}
        for name, value in expected.items()
    ):
        raise ValueError("retained module source incomplete")
    return hashlib.sha256(
        json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def inspection_documents(directory):
    """Bounded non-secret documents needed to attest interrupted initialization.

    Return original text so the owner can join these documents to the retained
    file hashes. Refuse credentials/overrides before putting metadata in logs.
    """
    directory = Path(directory)
    metadata = directory / "module/.terraform/terraform.tfstate"
    if not metadata.exists():
        return None
    names = ("module/.terraform/terraform.tfstate", "workspace.tfvars.json")
    documents = {}
    for name in names:
        path = directory / name
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or info.st_size > 16384
        ):
            raise ValueError("initialized preparation document is unsafe")
        documents[name] = path.read_text()
    _backend_document(json.loads(documents[names[0]]))
    # Variables are never printed: their selected identity is enough for the
    # owner, and the full variables file remains hashed by snapshot().
    variables = json.loads(documents.pop("workspace.tfvars.json"))
    documents["target"] = {
        key: variables[key]
        for key in ("account_id", "aws_region", "environment", "org_id", "workspace_id")
    }
    return documents


def _backend_document(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "terraform_version", "backend"}
        or value.get("version") != 3
        or value.get("terraform_version") != "1.9.8"
        or not isinstance(value.get("backend"), dict)
        or set(value["backend"]) != {"type", "config", "hash"}
        or value["backend"]["type"] != "s3"
        or not isinstance(value["backend"]["config"], dict)
    ):
        raise ValueError("retained backend is not initialization-only metadata")
    config = value["backend"]["config"]
    allowed = {
        "bucket",
        "region",
        "key",
        "encrypt",
        "dynamodb_table",
        "allowed_account_ids",
        "workspace_key_prefix",
    }
    if any(key not in allowed and item is not None for key, item in config.items()):
        raise ValueError("retained backend contains credentials or overrides")
    return config


def verify_incomplete_init(entries, source, documents, *, target, backend):
    """Only the maintained two-provider recipe with its AWS package absent.

    The qualified recipe runs checked init before plan and never removes an
    installed provider. This is not recovery for a completed init, a failed
    plan, an apply, or arbitrary retained Terraform state.
    """
    source = Path(source)
    if (
        not isinstance(documents, dict)
        or set(documents) != {"module/.terraform/terraform.tfstate", "target"}
        or documents["target"] != target
    ):
        raise ValueError("initialized preparation target differs")
    name = "module/.terraform/terraform.tfstate"
    text = documents[name]
    if (
        not isinstance(text, str)
        or len(text.encode()) > 16384
        or entries.get(name)
        != {"kind": "file", "sha256": hashlib.sha256(text.encode()).hexdigest()}
    ):
        raise ValueError("retained backend bytes differ from inspection")
    config = _backend_document(json.loads(text))
    key = (
        f"{target['environment']}/modules/superplane-workspaces/v2/"
        f"{target['org_id']}/{target['workspace_id']}/terraform.tfstate"
    )
    expected = {
        "bucket": backend["bucket"],
        "region": backend["region"],
        "dynamodb_table": backend["lock_table"],
        "key": key,
        "encrypt": True,
    }
    if (
        any(config.get(k) != v for k, v in expected.items())
        or config.get("allowed_account_ids") not in (None, [target["account_id"]])
        or config.get("workspace_key_prefix")
        not in (None, key.rsplit("/", 1)[0] + "/workspaces")
    ):
        raise ValueError("retained backend differs from installation/workspace")
    # Intentionally require the reviewed recipe's exact provider identities.
    # Adding providers or platforms needs a separate boundary review.
    locks = re.findall(
        r'provider "([^"]+)" \{\s*version\s*=\s*"([0-9.]+)"',
        (source / ".terraform.lock.hcl").read_text(),
    )
    if (
        dict(locks)
        != {
            "registry.terraform.io/hashicorp/aws": "6.65.0",
            "registry.terraform.io/hashicorp/tls": "4.4.1",
        }
        or len(locks) != 2
    ):
        raise ValueError("incomplete initialization recipe is unsupported")
    prefix = "module/.terraform/providers/registry.terraform.io/hashicorp/tls/4.4.1/linux_amd64"
    files = {prefix + "/LICENSE.txt", prefix + "/terraform-provider-tls_v4.4.1_x5"}
    directories = {
        "module/.terraform",
        *(
            "/".join(prefix.split("/")[:i])
            for i in range(3, len(prefix.split("/")) + 1)
        ),
    }
    projected = {}
    for name, entry in entries.items():
        if name == "module/.terraform/terraform.tfstate":
            continue
        if name in directories and entry == {"kind": "directory"}:
            continue
        if name in files and entry.get("kind") == "file":
            continue
        projected[name] = entry
    # Exact source, variables and empty review remain required. In particular,
    # every AWS-provider path, plan, state and unknown output still refuses.
    verify_pre_init(projected, source)
    return hashlib.sha256(
        json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def archive_preparation(root, identity, receipt):
    """Preserve exact inspected bytes under the immutable recovery receipt's key."""
    proof = json.loads(receipt["proof"])
    boundary = proof.get("preparation_boundary")
    if boundary is None:
        return
    if boundary.get("kind") not in {
        "before-terraform-init-v1",
        "incomplete-provider-install-v1",
    }:
        raise ValueError("unsupported retained preparation boundary")
    name = hashlib.sha256(
        json.dumps(list(identity), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    private = Path(root) / ("superplane-worker-" + str(os.getuid()))
    if private.is_symlink() or private.stat().st_uid != os.getuid():
        raise ValueError("original private state ownership differs")
    source = private / name
    if (
        source.is_symlink()
        or not source.is_dir()
        or snapshot(source) != boundary["entries"]
    ):
        raise ValueError("retained preparation changed after owner inspection")
    suffix = hashlib.sha256(receipt["reauthorization_id"].encode()).hexdigest()
    destination = private / (name + ".recovered-" + suffix)
    if destination.exists() or destination.is_symlink():
        raise ValueError("retained preparation already archived")
    # Kubelet fsGroup staging may have added group access. Tighten only this
    # worker-owned private directory; never chown or relax the shared volume.
    private.chmod(0o700)
    source.chmod(0o700)
    source.rename(destination)
