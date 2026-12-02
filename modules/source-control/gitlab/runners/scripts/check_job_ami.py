#!/usr/bin/env python3
"""Prepare/review/execute one disposable, credential-free final-AMI boot check.

No runner activation, release-lock edit, SSM command, IAM edit or image rebuild.
The saved request owns one instance and its delete-on-termination root volume.
"""
import argparse
import base64
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "ADP_AMI_CHECK_V1:"
SOURCES = ("scripts/check_job_ami.py", "image/check-job-host.py", "scripts/check_job_images.py",
           "templates/job-user-data.sh.tftpl", "bootstrap/verify_images.py", "image/buildkit.py",
           "scripts/build_job_ami.py", "image/prepare-job-host.sh", "image/scrub-builder.sh",
           "image/adp-image-builder-cleanup.service", "image/job-host.pkr.hcl")


class CheckError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise CheckError(reason)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def now():
    return datetime.now(timezone.utc)


def retain(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        os.chmod(temporary, 0o600)
        json.dump(value, stream, indent=2, default=str)
        stream.write("\n")
    temporary.replace(path)


def private_json(path, checksum=None):
    require(path.is_absolute() and path.is_file() and not path.is_symlink()
            and path.stat().st_mode & 0o077 == 0 and path.stat().st_size < 131072, "private_input_invalid")
    raw = path.read_bytes()
    require(checksum is None or sha(raw) == checksum, "input_checksum_mismatch")
    return json.loads(raw)


def check_config(config):
    patterns = {"account_id": r"[0-9]{12}", "region": r"[a-z]{2}(-[a-z]+)+-[0-9]+",
                "source_revision": r"[0-9a-f]{40}", "vpc_id": r"vpc-[0-9a-f]{8,17}",
                "subnet_id": r"subnet-[0-9a-f]{8,17}", "security_group_id": r"sg-[0-9a-f]{8,17}",
                "ami_id": r"ami-[0-9a-f]{8,17}", "cluster_name": r"[a-zA-Z0-9_-]{1,100}",
                "aws_profile": r"[a-zA-Z0-9_.@-]{1,100}"}
    for key, pattern in patterns.items():
        require(isinstance(config.get(key), str) and re.fullmatch(pattern, config[key]), "invalid_" + key)
    for key in ("operation_id", "build_operation_id"):
        require(str(uuid.UUID(config[key])) == config[key], "invalid_" + key)
    require(config["operation_id"] != config["build_operation_id"], "build_operation_reused")
    require(config.get("instance_profile", "missing") is None, "probe_must_have_no_profile")
    require(re.fullmatch(r"arn:aws:iam::" + config["account_id"] + r":role/[A-Za-z0-9_+=,.@/-]+",
                         config.get("expected_role_arn", "")), "invalid_operator")
    backend = config["backend"]
    require(backend == {"bucket": "adp-terraform-state-" + config["account_id"],
                        "key": "dev/modules/gitlab-runner-image-builder/terraform.tfstate",
                        "region": config["region"]}, "unreviewed_foundation_backend")


def source_binding(config, build, images, root=ROOT):
    check_config(config)
    require(build.get("status") == "candidate_produced" and build.get("ami_produced") is True
            and build.get("live_qualified") is False and build.get("post_snapshot_boot_verified") is False,
            "candidate_receipt_invalid")
    require(build["source_revision"] == images["source_revision"] == config["source_revision"]
            and build["operation_id"] == config["build_operation_id"], "build_source_or_operation_mismatch")
    require(images["account_id"] == config["account_id"] and images["region"] == config["region"]
            and images.get("status") == "images_published" and images.get("local_only") is False,
            "runtime_receipt_invalid")
    host = build["host_ami_candidate"]
    require(host["image_id"] == config["ami_id"] and host["owner_id"] == config["account_id"]
            and host["architecture"] == "x86_64", "candidate_scope_mismatch")
    for key, path in (("bootstrap_sha256", "templates/job-user-data.sh.tftpl"),
                      ("image_verifier_sha256", "bootstrap/verify_images.py"), ("buildkit_sha256", "image/buildkit.py")):
        require(host[key] == sha((root / path).read_bytes()), "baked_source_changed")
    for name in ("job", "helper"):
        require(re.fullmatch(re.escape(config["account_id"] + ".dkr.ecr." + config["region"] +
                                      ".amazonaws.com/adp-gitlab-runner-" + name + ":" + config["source_revision"])
                             + r"@sha256:[0-9a-f]{64}", images["images"][name]), "image_reference_invalid")
    require(host["images_sha256"] == sha((images["images"]["job"] + "\n" + images["images"]["helper"] + "\n").encode()),
            "image_pair_mismatch")
    identity = build["builder_identity"]
    require(re.fullmatch(r"[0-9a-f]{64}", identity["machine_id_sha256"])
            and identity["ssh_host_public_key_sha256"]
            and all(re.fullmatch(r"[0-9a-f]{64}", value) for value in identity["ssh_host_public_key_sha256"]),
            "builder_identity_evidence_missing")
    binding = {key: config[key] for key in ("account_id", "region", "source_revision", "operation_id", "ami_id")}
    binding.update(builder_identity=identity, job_image=images["images"]["job"], helper_image=images["images"]["helper"],
                   bootstrap_sha256=host["bootstrap_sha256"], image_verifier_sha256=host["image_verifier_sha256"],
                   docker_engine_version=host["docker_engine_version"],
                   image_checker_sha256=sha((root / "scripts/check_job_images.py").read_bytes()))
    binding["binding_sha256"] = sha(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode())
    return binding


def user_data(binding, root=ROOT):
    payload = {"binding": binding, "host": (root / "image/check-job-host.py").read_text(),
               "checker": (root / "scripts/check_job_images.py").read_text()}
    encoded = base64.b64encode(gzip.compress(json.dumps(payload).encode(), mtime=0)).decode()
    script = ("#!/bin/bash\nset -euo pipefail\numask 077\npython3 - <<'ADP_CHECK'\n"
              "import base64,gzip,json\n"
              f"data=json.loads(gzip.decompress(base64.b64decode('{encoded}')))\n"
              "scope={'__name__':'reviewed_ami_check'}\n"
              "exec(compile(data['host'],'reviewed_ami_check','exec'),scope)\n"
              "scope['main'](data['binding'],data['checker'])\nADP_CHECK\n")
    require(len(script.encode()) <= 16384, "user_data_too_large")
    return script


def tags(config):
    return {"Project": "adp", "Environment": "dev", "Module": "gitlab-runner-image-check",
            "SourceRevision": config["source_revision"], "OperationId": config["operation_id"]}


def launch_request(config, script):
    return {"ImageId": config["ami_id"], "InstanceType": "t3.large", "MinCount": 1, "MaxCount": 1,
            "ClientToken": config["operation_id"], "UserData": script,
            "NetworkInterfaces": [{"DeviceIndex": 0, "SubnetId": config["subnet_id"],
                                   "Groups": [config["security_group_id"]], "AssociatePublicIpAddress": False,
                                   "DeleteOnTermination": True}],
            "MetadataOptions": {"HttpTokens": "required", "HttpEndpoint": "enabled",
                                "HttpPutResponseHopLimit": 1, "HttpProtocolIpv6": "disabled"},
            "BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 40,
                                     "VolumeType": "gp3", "Encrypted": True, "DeleteOnTermination": True}}],
            "TagSpecifications": [{"ResourceType": kind, "Tags": [{"Key": k, "Value": v} for k, v in tags(config).items()]}
                                  for kind in ("instance", "volume")],
            "InstanceInitiatedShutdownBehavior": "stop"}


def backend_readback(session, config):
    b = config["backend"]
    response = session.client("s3", region_name=b["region"]).get_object(Bucket=b["bucket"], Key=b["key"])
    raw = response["Body"].read()
    state = json.loads(raw)
    groups = [i["attributes"] for r in state.get("resources", [])
              if r.get("mode") == "managed" and r.get("type") == "aws_security_group" and r.get("name") == "image_builder"
              for i in r.get("instances", [])]
    require(state.get("outputs", {}).get("builder_security_group_id", {}).get("value") == config["security_group_id"]
            and len(groups) == 1 and groups[0].get("id") == config["security_group_id"]
            and groups[0].get("vpc_id") == config["vpc_id"], "builder_security_group_not_in_original_state")
    return {"bucket": b["bucket"], "key": b["key"], "sha256": sha(raw),
            "lineage": state["lineage"], "serial": state["serial"], "builder_security_group_id": config["security_group_id"]}


def normalized(value):
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return sorted((normalized(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    return value


def verify_source_checkout(config):
    require(config["source_revision"] == os.environ.get("ADP_SOURCE_SHA"), "source_environment_mismatch")
    top = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=ROOT, text=True).strip())
    require(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip() == config["source_revision"],
            "source_checkout_mismatch")
    for name in SOURCES:
        path = ROOT / name
        published = subprocess.check_output(["git", "show", config["source_revision"] + ":" + str(path.relative_to(top))], cwd=ROOT)
        require(published == path.read_bytes(), "uncommitted_execution_source")


def preflight(session, config, build, images, *, require_absent):
    identity = session.client("sts").get_caller_identity()
    role = config["expected_role_arn"].rsplit("/", 1)[-1]
    require(identity["Account"] == config["account_id"] and identity["Arn"].startswith(
        f"arn:aws:sts::{config['account_id']}:assumed-role/{role}/"), "wrong_operator")
    ec2 = session.client("ec2")
    cluster = session.client("eks").describe_cluster(name=config["cluster_name"])["cluster"]
    require(cluster["status"] == "ACTIVE" and cluster["resourcesVpcConfig"]["vpcId"] == config["vpc_id"], "wrong_cluster_vpc")
    subnet = ec2.describe_subnets(SubnetIds=[config["subnet_id"]])["Subnets"]
    require(len(subnet) == 1 and subnet[0]["VpcId"] == config["vpc_id"] and subnet[0]["OwnerId"] == config["account_id"]
            and subnet[0]["MapPublicIpOnLaunch"] is False, "wrong_or_public_subnet")
    groups = ec2.describe_security_groups(GroupIds=[config["security_group_id"]])["SecurityGroups"]
    require(len(groups) == 1 and groups[0]["VpcId"] == config["vpc_id"] and groups[0]["OwnerId"] == config["account_id"]
            and groups[0]["IpPermissions"] == [] and {x["Key"]: x["Value"] for x in groups[0].get("Tags", [])}.get("Module")
            == "gitlab-runner-image-builder", "wrong_or_open_security_group")
    rows = ec2.describe_images(ImageIds=[config["ami_id"]], Owners=[config["account_id"]])["Images"]
    require(len(rows) == 1, "candidate_missing")
    image = rows[0]
    observed_tags = {x["Key"]: x["Value"] for x in image.get("Tags", [])}
    require(image["ImageId"] == config["ami_id"] and image["State"] == "available" and image["Public"] is False
            and image["OwnerId"] == config["account_id"] and image["Architecture"] == "x86_64"
            and image["RootDeviceName"] == "/dev/xvda" and len(image["BlockDeviceMappings"]) == 1
            and image["BlockDeviceMappings"][0]["Ebs"]["Encrypted"] is True, "candidate_metadata_mismatch")
    require(observed_tags.get("SourceRevision") == config["source_revision"]
            and observed_tags.get("OperationId") == config["build_operation_id"]
            and observed_tags.get("Module") == "gitlab-runner-image-builder", "candidate_ownership_mismatch")
    for name in ("bootstrap_sha256", "buildkit_sha256", "images_sha256", "image_verifier_sha256"):
        require(observed_tags.get("adp:gitlab-runner:" + name.replace("_", "-")) == build["host_ami_candidate"][name],
                "candidate_hash_tags_mismatch")
    ecr = session.client("ecr")
    for name in ("job", "helper"):
        row = ecr.describe_images(registryId=config["account_id"], repositoryName="adp-gitlab-runner-" + name,
                                  imageIds=[{"imageTag": config["source_revision"]}])["imageDetails"]
        require(len(row) == 1 and row[0]["imageDigest"] == images["images"][name].split("@", 1)[1], "published_image_changed")
    if require_absent:
        require(not operation_instances(ec2, config), "operation_exists_reconcile_before_retry")
    return {"account": identity["Account"], "principal": identity["Arn"], "ami": image,
            "builder_security_group": normalized(groups[0]),
            "backend": backend_readback(session, config)}


def operation_instances(ec2, config):
    rows = ec2.describe_instances(Filters=[{"Name": "client-token", "Values": [config["operation_id"]]}])
    return [i for r in rows["Reservations"] for i in r["Instances"]]


def owned_instance(ec2, config, instance_id, script, *, terminated=False, snapshot_id=None):
    rows = ec2.describe_instances(InstanceIds=[instance_id])
    rows = [i for r in rows["Reservations"] for i in r["Instances"]]
    require(len(rows) == 1, "probe_instance_missing")
    i = rows[0]
    require(i["InstanceId"] == instance_id and i["ImageId"] == config["ami_id"]
            and i["ClientToken"] == config["operation_id"] and i["InstanceType"] == "t3.large"
            and all({x["Key"]: x["Value"] for x in i.get("Tags", [])}.get(k) == v for k, v in tags(config).items())
            and not i.get("IamInstanceProfile") and not i.get("KeyName") and not i.get("PublicIpAddress"), "probe_ownership_changed")
    if terminated:
        require(i["State"]["Name"] == "terminated", "probe_not_terminated")
        return i
    require(i["VpcId"] == config["vpc_id"] and i["SubnetId"] == config["subnet_id"]
            and {g["GroupId"] for g in i["SecurityGroups"]} == {config["security_group_id"]}
            and len(i["NetworkInterfaces"]) == 1 and not i["NetworkInterfaces"][0].get("Ipv6Addresses")
            and i["MetadataOptions"]["HttpTokens"] == "required" and i["MetadataOptions"]["HttpProtocolIpv6"] == "disabled"
            and i["MetadataOptions"]["HttpPutResponseHopLimit"] == 1, "probe_network_or_metadata_changed")
    encoded = ec2.describe_instance_attribute(InstanceId=instance_id, Attribute="userData")["UserData"].get("Value", "")
    require(base64.b64decode(encoded, validate=True).decode() == script, "probe_userdata_changed")
    mappings = i["BlockDeviceMappings"]
    require(len(mappings) == 1 and mappings[0]["DeviceName"] == "/dev/xvda"
            and mappings[0]["Ebs"]["DeleteOnTermination"] is True, "probe_volume_scope_changed")
    volume = ec2.describe_volumes(VolumeIds=[mappings[0]["Ebs"]["VolumeId"]])["Volumes"]
    require(len(volume) == 1 and volume[0]["Encrypted"] is True and volume[0]["Size"] == 40
            and volume[0]["SnapshotId"] == snapshot_id
            and all({x["Key"]: x["Value"] for x in volume[0].get("Tags", [])}.get(k) == v for k, v in tags(config).items())
            and len(volume[0]["Attachments"]) == 1 and volume[0]["Attachments"][0]["InstanceId"] == instance_id
            and volume[0]["Attachments"][0]["Device"] == "/dev/xvda", "probe_root_volume_ownership_changed")
    return i


def parse_records(console, binding, instance_id):
    # Botocore's after-call.ec2.GetConsoleOutput handler already decodes the
    # API's outer base64. Only our individual framed records remain encoded.
    require(isinstance(console, str), "console_output_invalid")
    raw = console.encode()
    require(len(raw) <= 1024 * 1024, "console_too_large")
    # EC2 may insert timestamps into serial output. Only strip valid wrappers.
    def remove_stamp(match):
        try:
            datetime.fromisoformat(match[1].decode())
            return b""
        except ValueError:
            return match[0]
    raw = re.sub(rb"\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6})\]", remove_stamp, raw)
    records = []
    for line in raw.splitlines():
        if not line.startswith(PREFIX.encode()):
            continue
        payload = base64.b64decode(line[len(PREFIX):], validate=True)
        require(len(payload) <= 16384, "console_record_too_large")
        row = json.loads(payload)
        require(row["schema_version"] == 1 and row["binding_sha256"] == binding["binding_sha256"]
                and row["operation_id"] == binding["operation_id"] and row["source_revision"] == binding["source_revision"]
                and row["instance_id"] == instance_id and row["stage"] in ("pristine", "complete")
                and row["status"] in ("passed", "failed") and str(uuid.UUID(row["boot_id"])) == row["boot_id"]
                and type(row["observed_at_unix_ns"]) is int, "console_binding_mismatch")
        records.append(row)
    return records


def console_envelope(response, instance, polled_at):
    metadata = response.get("ResponseMetadata", {})
    require(response.get("InstanceId") == instance["InstanceId"] and metadata.get("HTTPStatusCode") == 200
            and re.fullmatch(r"[A-Za-z0-9-]{8,128}", metadata.get("RequestId", "")), "console_provider_identity_invalid")
    if not response.get("Output"):
        return
    timestamp = response.get("Timestamp")
    require(isinstance(timestamp, datetime) and timestamp.tzinfo is not None
            and instance["LaunchTime"] <= timestamp <= polled_at, "console_provider_timestamp_invalid")


def merge_records(previous, incoming):
    merged = {row["stage"]: row for row in previous}
    for row in incoming:
        require(row["stage"] not in merged or merged[row["stage"]] == row, "console_records_conflict")
        merged[row["stage"]] = row
    return list(merged.values())


def final_proof(records, instance, binding, provider_time):
    rows = {row["stage"]: row for row in records}
    require(set(rows) == {"pristine", "complete"}, "console_proof_incomplete")
    first, last = rows["pristine"], rows["complete"]
    require(first["status"] == last["status"] == "passed" and first["boot_id"] == last["boot_id"], "host_check_failed")
    lower = int(instance["LaunchTime"].timestamp()) * 10**9
    upper = (int(provider_time.timestamp()) + 2) * 10**9
    require(lower <= first["observed_at_unix_ns"] < last["observed_at_unix_ns"] <= upper, "host_timestamps_unbound")
    pristine = first["data"]
    require(pristine["instance_id"] == instance["InstanceId"]
            and all(pristine.get(key) is True for key in ("scrub_marker_verified", "builder_residue_absent",
                    "ssm_masked_inactive", "cloud_instance_is_current", "admission_closed"))
            and pristine["machine_id_sha256"] != binding["builder_identity"]["machine_id_sha256"]
            and pristine["ssh_host_public_key_sha256"]
            and not set(pristine["ssh_host_public_key_sha256"]) & set(binding["builder_identity"]["ssh_host_public_key_sha256"]),
            "pristine_proof_invalid")
    rounds = last["data"]["rounds"]
    require([r["stage"] for r in rounds] == ["after_boot", "after_docker_restart"], "restart_proof_missing")
    for row in rounds:
        require(all(row.get(key) is True for key in ("exact_local_digests_verified", "firewall_verified", "admission_closed",
                                                    "no_new_privileges"))
                and all(row.get(key) == "pass" for key in ("actual_helper_cache_init", "job_volume_writes", "static_ci_helper"))
                and row.get("uid") == 10001 and row.get("capabilities") == "none" and row.get("network") == "none"
                and row.get("live_gitlab_transfers_verified") is False, "image_runtime_proof_invalid")
    require(last["data"].get("post_snapshot_boot_verified") is True and last["data"].get("live_qualified") is False
            and last["data"].get("docker_engine_version") == binding["docker_engine_version"],
            "invalid_qualification_claim")
    return last["data"]


def cleanup(ec2, config, plan, receipt, persist=lambda: None):
    rows = operation_instances(ec2, config)
    require(len(rows) <= 1, "ambiguous_owned_instances")
    if not rows:
        # An absent Describe result cannot disambiguate a timed-out RunInstances.
        # Keep the client token and plan for explicit reconciliation; never replay.
        raise CheckError("launch_outcome_ambiguous_reconcile_client_token")
    instance_id = rows[0]["InstanceId"]
    require(not receipt.get("instance_id") or receipt["instance_id"] == instance_id, "cleanup_instance_substituted")
    volume_id = receipt.get("volume_id")
    if rows[0]["State"]["Name"] != "terminated":
        snapshot = plan["preflight"]["ami"]["BlockDeviceMappings"][0]["Ebs"]["SnapshotId"]
        instance = owned_instance(ec2, config, instance_id, plan["launch"]["UserData"], snapshot_id=snapshot)
        actual_volume = instance["BlockDeviceMappings"][0]["Ebs"]["VolumeId"]
        require(volume_id is None or volume_id == actual_volume, "cleanup_volume_substituted")
        volume_id = actual_volume
        receipt.update(instance_id=instance_id, volume_id=volume_id)
        persist()  # Survive interruption after termination removed the mapping.
        ec2.terminate_instances(InstanceIds=[instance_id])
        ec2.get_waiter("instance_terminated").wait(InstanceIds=[instance_id], WaiterConfig={"Delay": 5, "MaxAttempts": 60})
    owned_instance(ec2, config, instance_id, plan["launch"]["UserData"], terminated=True)
    # Never delete a volume manually. AWS must remove the exact owned boot disk.
    require(volume_id is not None, "root_volume_identity_unavailable")
    for attempt in range(30):
        try:
            ec2.describe_volumes(VolumeIds=[volume_id])
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") == "InvalidVolume.NotFound":
                break
            raise
        require(attempt < 29, "owned_root_volume_retained")
        time.sleep(2)
    require(all(i["State"]["Name"] == "terminated" for i in operation_instances(ec2, config)), "owned_instance_retained")
    require(not ec2.describe_volumes(Filters=[{"Name": "tag:OperationId", "Values": [config["operation_id"]]}])["Volumes"],
            "owned_volume_retained")
    return {"instance_id": instance_id, "volume_id": volume_id, "instance_terminated": True,
            "volumes_absent": True}


def prepare(args, session):
    config = private_json(args.config)
    build = private_json(args.build_receipt, args.build_sha256)
    images = private_json(args.images, args.images_sha256)
    require(build["images_receipt_sha256"] == args.images_sha256, "image_receipt_not_bound_to_build")
    binding = source_binding(config, build, images)
    verify_source_checkout(config)
    proof = preflight(session, config, build, images, require_absent=True)
    require(args.output.is_absolute() and not args.output.exists(), "output_exists_or_not_absolute")
    args.output.mkdir(mode=0o700, parents=True)
    plan = {"schema_version": 1, "created_at": now().isoformat(), "expires_at": (now() + timedelta(hours=4)).isoformat(),
            "config": config, "binding": binding, "build_receipt": build, "images_receipt": images,
            "inputs": {"build_receipt_sha256": args.build_sha256, "images_receipt_sha256": args.images_sha256},
            "sources": {name: sha((ROOT / name).read_bytes()) for name in SOURCES},
            "preflight": proof, "launch": launch_request(config, user_data(binding)),
            "cleanup": "Exact operation ClientToken instance and delete-on-termination root volume only; retain AMI/snapshots/foundation",
            "iam_changes": [], "passrole": [], "native_execution_approved": False,
            "post_snapshot_boot_verified": False, "live_qualified": False}
    retain(args.output / "plan.private.json", plan)
    print(json.dumps({"status": "prepared_no_cloud_mutations", "plan": str(args.output / "plan.private.json"),
                      "plan_sha256": sha((args.output / "plan.private.json").read_bytes())}))


def execute(args, session):
    plan = private_json(args.plan, args.plan_sha256)
    config = plan["config"]
    binding = source_binding(config, plan["build_receipt"], plan["images_receipt"])
    require(binding == plan["binding"] and plan["launch"] == launch_request(config, user_data(binding))
            and plan["sources"] == {name: sha((ROOT / name).read_bytes()) for name in SOURCES}, "saved_plan_or_source_changed")
    verify_source_checkout(config)
    out = args.plan.parent
    path = out / "execution.private.json"
    if args.cleanup:
        receipt = private_json(path)
        require(receipt.get("status") != "post_snapshot_verified", "completed_probe_must_not_replay")
        require(receipt["plan_sha256"] == args.plan_sha256 and receipt["operation_id"] == config["operation_id"], "cleanup_receipt_unbound")
        retain(out / ("before-cleanup-" + now().strftime("%Y%m%dT%H%M%S%fZ") + ".private.json"), receipt)
        receipt.pop("cleanup_error", None)
    else:
        require(now() < datetime.fromisoformat(plan["expires_at"]) and not path.exists(), "plan_expired_or_execution_exists")
        receipt = {"status": "starting", "started_at": now().isoformat(), "operation_id": config["operation_id"],
                   "plan_sha256": args.plan_sha256, "post_snapshot_boot_verified": False, "live_qualified": False}
    proof = preflight(session, config, plan["build_receipt"], plan["images_receipt"], require_absent=not args.cleanup)
    require(proof["backend"] == plan["preflight"]["backend"], "original_backend_changed")
    require(proof["builder_security_group"] == plan["preflight"]["builder_security_group"], "builder_security_group_changed")
    ec2 = session.client("ec2")
    failure = None
    try:
        if not args.cleanup:
            receipt["status"] = "launch_requested"
            retain(path, receipt)  # Durable before the potentially ambiguous API call.
            launched = ec2.run_instances(**plan["launch"])
            require(len(launched["Instances"]) == 1, "unexpected_launch_count")
            receipt["instance_id"] = launched["Instances"][0]["InstanceId"]
            retain(path, receipt)
            ec2.get_waiter("instance_running").wait(InstanceIds=[receipt["instance_id"]], WaiterConfig={"Delay": 5, "MaxAttempts": 60})
            snapshot = plan["preflight"]["ami"]["BlockDeviceMappings"][0]["Ebs"]["SnapshotId"]
            instance = owned_instance(ec2, config, receipt["instance_id"], plan["launch"]["UserData"], snapshot_id=snapshot)
            receipt["volume_id"] = instance["BlockDeviceMappings"][0]["Ebs"]["VolumeId"]
            retain(out / "instance.private.json", instance)
            retain(path, receipt)
            directory = out / "console"
            directory.mkdir(mode=0o700)
            records = []
            for attempt in range(60):
                response = ec2.get_console_output(InstanceId=receipt["instance_id"], Latest=True)
                polled_at = now()
                retain(directory / f"{attempt:03d}.private.json", {"polled_at": polled_at.isoformat(), "provider": response})
                console_envelope(response, instance, polled_at)
                incoming = parse_records(response.get("Output", ""), binding, receipt["instance_id"])
                records = merge_records(records, incoming)
                retain(out / "host-records.private.json", records)
                if any(row["stage"] == "complete" for row in records):
                    receipt["host_proof"] = final_proof(records, instance, binding, response["Timestamp"])
                    break
                require(attempt < 59, "host_console_proof_timeout")
                time.sleep(10)
    except Exception as error:
        failure = {"reason": str(error) if isinstance(error, CheckError) else type(error).__name__,
                   "aws_error_code": getattr(error, "response", {}).get("Error", {}).get("Code")}
    finally:
        receipt.pop("retained_ami_snapshot_foundation_verified", None)
        try:
            receipt["cleanup"] = cleanup(ec2, config, plan, receipt, lambda: retain(path, receipt))
            after = preflight(session, config, plan["build_receipt"], plan["images_receipt"], require_absent=False)
            retain(out / "retained-after.private.json", after)
            receipt["backend_after"] = after["backend"]
            require(receipt["backend_after"] == plan["preflight"]["backend"], "original_backend_changed")
            require(after["builder_security_group"] == plan["preflight"]["builder_security_group"], "retained_security_group_changed")
            require(after["ami"]["BlockDeviceMappings"] == plan["preflight"]["ami"]["BlockDeviceMappings"], "retained_ami_snapshot_changed")
            receipt["retained_ami_snapshot_foundation_verified"] = True
        except Exception as error:
            receipt["cleanup_error"] = {"reason": str(error) if isinstance(error, CheckError) else type(error).__name__,
                                        "aws_error_code": getattr(error, "response", {}).get("Error", {}).get("Code")}
        receipt["finished_at"] = now().isoformat()
        receipt["failure"] = failure
        # Recovery cleans up only. It cannot promote a prior JSON claim without
        # replaying and revalidating its provider-bound host evidence.
        good = not args.cleanup and not failure and "cleanup_error" not in receipt and bool(receipt.get("host_proof"))
        receipt["status"] = "post_snapshot_verified" if good else "cleanup_verified" if args.cleanup and "cleanup_error" not in receipt else "failed_inspect_retained_evidence"
        receipt["post_snapshot_boot_verified"] = good
        receipt["live_qualified"] = False
        retain(path, receipt)
    print(json.dumps({"status": receipt["status"], "receipt": str(path), "live_qualified": False}))
    require(receipt["status"] in ("post_snapshot_verified", "cleanup_verified"), "probe_did_not_complete")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--aws-profile", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--build-receipt", type=Path)
    parser.add_argument("--build-sha256")
    parser.add_argument("--images", type=Path)
    parser.add_argument("--images-sha256")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--plan-sha256")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true", help="Execute the natively reviewed exact plan checksum")
    mode.add_argument("--cleanup", action="store_true", help="Reconcile an interrupted plan's exact owned temporary instance")
    args = parser.parse_args()
    import boto3
    if args.execute or args.cleanup:
        require(args.plan and args.plan_sha256, "saved_plan_required")
        config = private_json(args.plan, args.plan_sha256)["config"]
    else:
        require(all((args.config, args.build_receipt, args.build_sha256, args.images, args.images_sha256, args.output)), "preparation_inputs_required")
        config = private_json(args.config)
    require(config["region"] == args.region and config["aws_profile"] == args.aws_profile, "profile_region_mismatch")
    session = boto3.Session(profile_name=args.aws_profile, region_name=args.region)
    if args.execute or args.cleanup:
        execute(args, session)
    else:
        prepare(args, session)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"status": "refused_or_failed", "reason": str(error) if isinstance(error, CheckError) else type(error).__name__,
                          "aws_error_code": getattr(error, "response", {}).get("Error", {}).get("Code"), "live_qualified": False}))
        raise SystemExit(1) from None
