#!/usr/bin/env python3
"""Hand the verified image bootstrap's model pin to its foundation state.

The image release can publish crew-model-id before the foundation exists. Import
only that pin, without changing SSM, before the normal fresh Terraform plan.
Already managed parameters (including an explicitly selected new model) stay on
the ordinary Terraform update path. This is not a general resource adopter.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess


ADDRESS = 'aws_ssm_parameter.stage["crew-model-id"]'


def command(argv, *, json_output=True):
    result = subprocess.run(argv, capture_output=True, text=True)
    if result.returncode:
        # In particular, a denied read must never be treated as an absent pin.
        raise ValueError(f"{argv[0]} {argv[1]} failed: {result.stderr.strip()}")
    return json.loads(result.stdout) if json_output and result.stdout.strip() else {}


def resources(module):
    yield from module.get("resources", [])
    for child in module.get("child_modules", []):
        yield from resources(child)


def reconcile(args, run=command):
    if not re.fullmatch(r"[0-9]{12}", args.account) or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", args.environment):
        raise ValueError("Invalid target account or environment")
    prefix = f"/adp/{args.environment}/dev-box/"
    name = prefix + "crew-model-id"
    arn = f"arn:aws:ssm:{args.region}:{args.account}:parameter{name}"
    terraform = ["terraform", f"-chdir={args.terraform_dir}"]

    def aws(service, operation, *options):
        return run(["aws", service, operation, *options, "--region", args.region,
                    "--output", "json", "--no-cli-pager"])

    if aws("sts", "get-caller-identity").get("Account") != args.account:
        raise ValueError("The active AWS identity differs from the Dev Box account")
    state = run([*terraform, "show", "-json"]) or {}
    owned = None
    for resource in resources((state.get("values") or {}).get("root_module") or {}):
        if resource.get("mode") != "managed":
            continue
        values = resource.get("values", {})
        if resource.get("address") == ADDRESS:
            if values.get("name") != name or values.get("arn") != arn or values.get("type") != "String":
                raise ValueError("The foundation model-pin address tracks an incompatible parameter")
            owned = resource
        elif resource.get("type") == "aws_ssm_parameter" and values.get("name") == name:
            raise ValueError("Another address already owns the model pin in this backend")
    if owned is not None:
        return {"status": "already_managed", "address": ADDRESS, "parameter_arn": arn}

    pins = aws("ssm", "get-parameters", "--names", name, "--no-with-decryption")
    if pins.get("InvalidParameters") == [name] and not pins.get("Parameters"):
        return {"status": "absent", "address": ADDRESS, "parameter_arn": arn}
    rows = pins.get("Parameters", [])
    if pins.get("InvalidParameters") or len(rows) != 1:
        raise ValueError("Ambiguous model-pin response")
    parameter = rows[0]
    if (parameter.get("Name") != name or parameter.get("ARN") != arn
            or parameter.get("Type") != "String" or parameter.get("DataType") != "text"
            or not args.model or parameter.get("Value") != args.model):
        raise ValueError("Existing model pin differs from the selected account, region, type or model")

    # Bind the pin to the image actually being reused, not to the new installer's
    # HEAD: a source-only installer fix must not force another image build.
    expected = {"image-id": args.image_id, "image-revision": args.image_revision,
                "image-source-revision": args.source_revision, "profile-revision": args.profile_revision}
    if (not re.fullmatch(r"ami-[0-9a-f]{8,17}", args.image_id)
            or not re.fullmatch(r"[0-9a-f]{40}", args.source_revision)
            or not args.profile_revision or not args.image_revision.endswith("-crew-" + args.profile_revision)):
        raise ValueError("An untracked model pin needs a verified Crew image release")
    release = aws("ssm", "get-parameters", "--names", *(prefix + key for key in expected), "--no-with-decryption")
    release_rows = {row["Name"]: row for row in release.get("Parameters", [])}
    if release.get("InvalidParameters") or len(release_rows) != len(expected):
        raise ValueError("The model pin has no complete image release binding")
    for key, value in expected.items():
        row = release_rows.get(prefix + key, {})
        if (row.get("Value") != value or row.get("Type") != "String"
                or row.get("ARN") != f"arn:aws:ssm:{args.region}:{args.account}:parameter{prefix}{key}"):
            raise ValueError("The model pin's image release belongs to different inputs")
    image_rows = aws("ec2", "describe-images", "--image-ids", args.image_id).get("Images", [])
    image_tags = {"adp:component": "dev-box", "adp:image-revision": args.image_revision,
                  "adp:source-revision": args.source_revision, "adp:profile-revision": args.profile_revision}
    if len(image_rows) != 1 or image_rows[0].get("OwnerId") != args.account or image_rows[0].get("ImageId") != args.image_id:
        raise ValueError("The model pin's Crew image is not owned by the selected account")
    tags = {tag["Key"]: tag["Value"] for tag in image_rows[0].get("Tags", [])}
    if any(tags.get(key) != value for key, value in image_tags.items()):
        raise ValueError("The model pin's Crew image tags differ from its release")

    def snapshot():
        value = aws("ssm", "get-parameters", "--names", name, "--no-with-decryption")
        metadata = aws("ssm", "describe-parameters", "--parameter-filters", f"Key=Name,Option=Equals,Values={name}")
        tags = aws("ssm", "list-tags-for-resource", "--resource-type", "Parameter", "--resource-id", name)
        tags["TagList"] = sorted(tags.get("TagList", []), key=lambda tag: tag["Key"])
        return {"value": value, "metadata": metadata, "tags": tags}

    before = snapshot()
    metadata = before["metadata"].get("Parameters", [])
    if before["value"] != pins or len(metadata) != 1 or metadata[0].get("Name") != name:
        raise ValueError("The model pin changed while its ownership was checked")
    details = metadata[0]
    if (details.get("Tier") != "Standard" or details.get("Type") != "String"
            or details.get("DataType") != "text" or details.get("Description")
            or details.get("AllowedPattern") or details.get("Policies")):
        raise ValueError("The existing model pin has metadata outside the image bootstrap contract")
    owned_tags = {"adp:component": "dev-box", "adp:deployment-id": args.deployment_id,
                  "adp:source-revision": args.source_revision}
    if any(owned_tags.get(tag["Key"]) != tag["Value"] for tag in before["tags"]["TagList"]):
        raise ValueError("The existing model pin has conflicting ownership tags")
    # Full foundation inputs are necessary even when importing one map entry.
    # Terraform import changes its original state only, never the live parameter.
    run([*terraform, "import", "-input=false", *args.terraform_args, ADDRESS, name], json_output=False)
    after = snapshot()
    if before != after:
        raise ValueError("The model pin changed during state adoption; inspect the original state before retrying")
    return {"status": "imported", "address": ADDRESS, "parameter_arn": arn,
            "model": args.model, "image_release": expected, "parameter_version": parameter["Version"],
            "live_value_metadata_tags_unchanged": True,
            "snapshot_sha256": hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("account", "environment", "region", "deployment-id", "model", "image-id",
                 "image-revision", "source-revision", "profile-revision", "terraform-dir", "receipt"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("terraform_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.terraform_args[:1] == ["--"]:
        args.terraform_args = args.terraform_args[1:]
    try:
        result = reconcile(args)
    except (ValueError, OSError) as error:
        parser.exit(1, f"Crew model pin adoption refused: {error}\n")
    receipt = Path(args.receipt)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    receipt.chmod(0o600)
    print(f"Crew model pin: {result['status']}; fresh foundation plan follows ({receipt})")


if __name__ == "__main__":
    main()
