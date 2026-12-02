"""Seal pinned closure observations for a separate protected consumer."""

import argparse
import base64
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

import checkpoint_store

MAX_RECEIPT = 1024 * 1024


def _private_manifest(path):
    path = Path(path)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("private launch manifest required")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
        metadata = os.fstat(source.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or
                stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_size > MAX_RECEIPT):
            raise ValueError("private bounded launch manifest required")
        raw = source.read(MAX_RECEIPT + 1)
    if not raw or len(raw) > MAX_RECEIPT:
        raise ValueError("private bounded launch manifest required")
    return raw


def admit(store, root, campaign_id, revision, launch_manifest, closure_manifest, environment):
    from verify_campaign import _pilot_pins

    selected = {name: environment.get(key) for name, key in (
        ("source_revision", "adp_source_revision"),
        ("definition_revision", "adp_definition_revision"),
        ("run_id", "GITHUB_RUN_ID"), ("run_attempt", "GITHUB_RUN_ATTEMPT"))}
    if (environment.get("GITHUB_ACTIONS") != "true" or
            environment.get("GITHUB_SHA") != environment.get("ADP_DEVLAKE_WORKFLOW_SHA") or
            not re.fullmatch(r"[a-f0-9]{40}", environment.get("GITHUB_SHA", "")) or
            not environment.get("adp_correlation") or
            not re.fullmatch(r"[a-f0-9]{64}", environment.get("adp_contract_digest", "")) or
            not re.fullmatch(r"[a-f0-9]{40}", selected["source_revision"] or "")):
        raise ValueError("native closure dispatch is missing or changed")
    digest = store.verify_final_index(root, campaign_id, revision)
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("sealed final index is unavailable")
    restored = _private_manifest(Path(root) / campaign_id / "manifest.json")
    if _private_manifest(launch_manifest) != restored:
        raise ValueError("native launch manifest differs from sealed campaign")
    try:
        original = json.loads(restored)
        closure = json.loads(_private_manifest(closure_manifest))
        s08 = closure.get("s08") if isinstance(closure, dict) else None
        s08_pins = _pilot_pins(s08) if isinstance(s08, dict) else None
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("closure manifest is invalid") from error
    if (not isinstance(original, dict) or not isinstance(closure, dict) or
            original.get("campaign_id") != campaign_id or
            closure.get("campaign_id") != campaign_id or
            not isinstance(closure.get("pilot"), dict) or
            _pilot_pins(closure) != (selected | {"component_digests": original.get("component_digests")}) or
            _pilot_pins(closure.get("pilot")) != _pilot_pins(original) or
            original.get("source_revision") != revision or
            s08_pins is None or
            s08_pins["source_revision"] != selected["source_revision"] or
            s08_pins["component_digests"] != original.get("component_digests") or
            (s08_pins["run_id"], s08_pins["run_attempt"]) in (
                (selected["run_id"], selected["run_attempt"]),
                (original.get("run_id"), original.get("run_attempt"))) or
            not re.fullmatch(r"[a-f0-9]{40}", s08.get("dispatch_revision", ""))):
        raise ValueError("closure or pilot pins differ from sealed campaign and native dispatch")
    return digest


def _receipt(raw, root, campaign_id, revision, closure_revision, *, selected=None, plan=None):
    if not raw or len(raw) > MAX_RECEIPT:
        raise ValueError("closure receipt is empty or exceeds its bound")
    try:
        receipt = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("closure receipt is invalid") from error
    qualified = selected is not None
    if (not isinstance(receipt, dict) or receipt.get("phase") != "closure" or
            receipt.get("status") not in (("pass",) if qualified else ("incomplete", "fail")) or
            receipt.get("scope") != ("live-evidence-evaluation" if qualified else "offline-evidence-evaluation") or
            receipt.get("source_revision") != closure_revision or
            not isinstance(receipt.get("pilot"), dict) or
            receipt["pilot"].get("source_revision") != revision or
            not isinstance(receipt.get("s08"), dict) or
            receipt["s08"].get("source_revision") != closure_revision or
            not isinstance(receipt.get("criteria"), dict) or len(receipt["criteria"]) != (60 if qualified else 49)):
        raise ValueError("only a pinned incomplete, failed or qualified closure receipt can be stored")
    from verify_campaign import _pilot_pins
    try:
        original = json.loads(_private_manifest(Path(root) / campaign_id / "manifest.json"))
        original_pins = _pilot_pins(original)
        receipt_pins = _pilot_pins(receipt["pilot"])
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("closure receipt lacks its sealed pilot predecessor") from error
    if original.get("campaign_id") != campaign_id or original_pins["source_revision"] != revision or receipt_pins != original_pins:
        raise ValueError("closure receipt differs from sealed pilot predecessor")

    if qualified:
        from verify_campaign import validate_closure_artifact
        if not isinstance(plan, dict):
            raise ValueError("qualified closure requires the frozen acceptance mapping")
        return validate_closure_artifact(receipt, plan, selected)

    from jsonschema import Draft202012Validator
    schema = json.loads(Path(__file__).with_name("campaign.schema.json").read_text())
    if not Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/closure_receipt"}).is_valid(receipt):
        raise ValueError("closure receipt does not match schema")
    return receipt


def _stage(closure_revision, selected):
    if selected is None:
        return "closure-incomplete"
    if (selected.get("source_revision") != closure_revision or
            any(not isinstance(selected.get(field), str) or not re.fullmatch(r"[a-f0-9]{40}", selected[field])
                for field in ("source_revision", "definition_revision", "dispatch_revision")) or
            any(not isinstance(selected.get(field), str) or not re.fullmatch(r"[1-9][0-9]{0,19}", selected[field])
                for field in ("run_id", "run_attempt"))):
        raise ValueError("qualified closure workflow pins are missing or changed")
    return f"closure-qualified-{closure_revision}-{selected['run_id']}-{selected['run_attempt']}"


def _envelope(store, root, campaign_id, revision, raw, closure_revision, *, selected=None, plan=None):
    _receipt(raw, root, campaign_id, revision, closure_revision, selected=selected, plan=plan)
    index_digest = store.verify_final_index(root, campaign_id, revision)
    return json.dumps({"campaign_id": campaign_id, "revision": revision,
                       "stage": _stage(closure_revision, selected), "final_index_sha256": index_digest,
                       "receipt_sha256": hashlib.sha256(raw).hexdigest(),
                       "receipt": base64.b64encode(raw).decode()},
                      sort_keys=True, separators=(",", ":")).encode()


def publish(store, root, campaign_id, revision, path, closure_revision=None, *, selected=None, plan=None):
    closure_revision = revision if closure_revision is None else closure_revision
    path = Path(path)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("private closure receipt path required")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
        metadata = os.fstat(source.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or
                stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_size > MAX_RECEIPT):
            raise ValueError("private bounded closure receipt required")
        raw = source.read(MAX_RECEIPT + 1)
    stage = _stage(closure_revision, selected)
    envelope = _envelope(store, root, campaign_id, revision, raw, closure_revision, selected=selected, plan=plan)
    if store.verify_final_index(root, campaign_id, revision) != json.loads(envelope)["final_index_sha256"]:
        raise ValueError("final index changed before closure receipt publication")
    try:
        store.client.put_object(
            Bucket=store.config["bucket"], Key=store._key(campaign_id, revision, stage),
            ExpectedBucketOwner=store.config["bucket_owner"], Body=envelope, IfNoneMatch="*",
            ServerSideEncryption="aws:kms", SSEKMSKeyId=store.config["kms_key_id"])
    except Exception:
        if store._read(campaign_id, revision, stage) != envelope:
            raise ValueError("conflicting or unavailable closure receipt") from None
    if store._read(campaign_id, revision, stage) != envelope:
        raise ValueError("closure receipt readback differs")
    return hashlib.sha256(envelope).hexdigest()


def verify(store, root, campaign_id, revision, closure_revision=None, *, selected=None, plan=None):
    closure_revision = revision if closure_revision is None else closure_revision
    stage = _stage(closure_revision, selected)
    raw = store._read(campaign_id, revision, stage)
    try:
        envelope = json.loads(raw)
        content = base64.b64decode(envelope["receipt"], validate=True)
    except (KeyError, TypeError, UnicodeError, ValueError) as error:
        raise ValueError("stored closure receipt is invalid") from error
    if (not isinstance(envelope, dict) or set(envelope) != {
            "campaign_id", "revision", "stage", "final_index_sha256", "receipt_sha256", "receipt"} or
            envelope["campaign_id"] != campaign_id or envelope["revision"] != revision or
            envelope["stage"] != stage or
            envelope["receipt_sha256"] != hashlib.sha256(content).hexdigest() or
            raw != _envelope(store, root, campaign_id, revision, content, closure_revision, selected=selected, plan=plan)):
        raise ValueError("stored closure receipt differs from verified final index")
    return _receipt(content, root, campaign_id, revision, closure_revision, selected=selected, plan=plan), hashlib.sha256(raw).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Persist and independently read back pinned closure observations")
    parser.add_argument("action", choices=("admit", "publish", "verify"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--closure-revision")
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--launch-manifest", type=Path)
    parser.add_argument("--closure-manifest", type=Path)
    parser.add_argument("--qualified", action="store_true")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--expected-sha256")
    args = parser.parse_args(argv)
    try:
        store = checkpoint_store.Store(args.config)
        selected = None
        plan = None
        if args.qualified:
            if os.environ.get("GITHUB_ACTIONS") != "true" or args.plan is None:
                raise ValueError("qualified closure needs a protected workflow and frozen mapping")
            selected = {field: os.environ.get(environment) for field, environment in (
                ("source_revision", "adp_source_revision"), ("definition_revision", "adp_definition_revision"),
                ("dispatch_revision", "GITHUB_SHA"), ("run_id", "GITHUB_RUN_ID"), ("run_attempt", "GITHUB_RUN_ATTEMPT"))}
            if os.environ.get("ADP_DEVLAKE_WORKFLOW_SHA") != selected["dispatch_revision"]:
                raise ValueError("qualified closure workflow definition differs")
            _stage(args.closure_revision or args.revision, selected)
            plan = json.loads(args.plan.read_bytes())
        if args.output is not None and (not args.qualified or args.action != "verify" or
                                       not re.fullmatch(r"[a-f0-9]{64}", args.expected_sha256 or "")):
            raise ValueError("qualified export requires the expected receipt digest")
        if args.action == "admit":
            if args.launch_manifest is None or args.closure_manifest is None:
                raise ValueError("native launch and closure manifests required")
            digest = admit(store, args.root, args.campaign_id, args.revision,
                           args.launch_manifest, args.closure_manifest, os.environ)
            print(json.dumps({"scope": "closure-dispatch-admitted", "final_index_sha256": digest}, sort_keys=True))
            return 0
        if args.action == "publish":
            if args.receipt is None:
                raise ValueError("private closure receipt required")
            digest = publish(store, args.root, args.campaign_id, args.revision, args.receipt,
                             args.closure_revision, selected=selected, plan=plan)
        else:
            receipt, digest = verify(store, args.root, args.campaign_id, args.revision, args.closure_revision,
                                     selected=selected, plan=plan)
            if args.expected_sha256 is not None and digest != args.expected_sha256:
                raise ValueError("qualified closure receipt digest changed")
            if args.output is not None:
                descriptor = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                with os.fdopen(descriptor, "w") as output:
                    json.dump(receipt, output, sort_keys=True)
        scope = "qualified-closure-readback" if args.qualified else "incomplete-closure-readback"
        print(json.dumps({"scope": scope, "sha256": digest}, sort_keys=True))
    except (ValueError, OSError, KeyError, TypeError):
        print("FAIL closure: private receipt or sealed final index is unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
