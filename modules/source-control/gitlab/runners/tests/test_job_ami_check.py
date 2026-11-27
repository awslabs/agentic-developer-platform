"""Synthetic fixtures exercise refusal/cleanup boundaries, not live AMI evidence."""
import base64
import copy
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import types

import pytest

ROOT = Path(__file__).resolve().parents[1]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


driver = module("ami_check", "scripts/check_job_ami.py")
host = module("ami_host_check", "image/check-job-host.py")


@pytest.fixture
def inputs():
    config = {"account_id": "123456789012", "aws_profile": "synthetic", "region": "us-east-1",
              "source_revision": "a" * 40, "operation_id": "00000000-0000-4000-8000-000000000002",
              "build_operation_id": "00000000-0000-4000-8000-000000000001", "vpc_id": "vpc-00000000",
              "subnet_id": "subnet-00000000", "security_group_id": "sg-00000000", "ami_id": "ami-00000000",
              "cluster_name": "synthetic-cluster", "instance_profile": None,
              "expected_role_arn": "arn:aws:iam::123456789012:role/test-operator",
              "backend": {"bucket": "adp-terraform-state-123456789012", "region": "us-east-1",
                          "key": "dev/modules/gitlab-runner-image-builder/terraform.tfstate"}}
    images = {"account_id": config["account_id"], "region": config["region"], "source_revision": config["source_revision"],
              "status": "images_published", "local_only": False,
              "images": {name: f"123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-gitlab-runner-{name}:" + "a" * 40 + "@sha256:" + letter * 64
                         for name, letter in (("job", "b"), ("helper", "c"))}}
    candidate = {"image_id": config["ami_id"], "owner_id": config["account_id"], "architecture": "x86_64",
                 "docker_engine_version": "25.0.18",
                 "images_sha256": driver.sha((images["images"]["job"] + "\n" + images["images"]["helper"] + "\n").encode())}
    for name, path in (("bootstrap_sha256", "templates/job-user-data.sh.tftpl"), ("buildkit_sha256", "image/buildkit.py"),
                       ("image_verifier_sha256", "bootstrap/verify_images.py")):
        candidate[name] = driver.sha((ROOT / path).read_bytes())
    build = {"status": "candidate_produced", "ami_produced": True, "live_qualified": False,
             "post_snapshot_boot_verified": False, "source_revision": config["source_revision"],
             "operation_id": config["build_operation_id"], "host_ami_candidate": candidate,
             "builder_identity": {"machine_id_sha256": "d" * 64, "ssh_host_public_key_sha256": ["e" * 64]}}
    return config, build, images


def test_prepared_launch_has_one_private_instance_no_profile_key_or_admission(inputs):
    config, build, images = inputs
    binding = driver.source_binding(config, build, images)
    script = driver.user_data(binding)
    request = driver.launch_request(config, script)
    assert request["MinCount"] == request["MaxCount"] == 1
    assert request["ClientToken"] == config["operation_id"]
    assert "IamInstanceProfile" not in request and "KeyName" not in request
    assert request["NetworkInterfaces"][0]["AssociatePublicIpAddress"] is False
    assert request["BlockDeviceMappings"][0]["Ebs"]["DeleteOnTermination"] is True
    assert request["MetadataOptions"]["HttpTokens"] == "required"
    assert len(script.encode()) <= 16384
    assert driver.user_data(binding) == script  # Saved request bytes are reproducible.
    assert subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True).returncode == 0


@pytest.mark.parametrize("change", [lambda c,b,i: c.update(instance_profile="admin"),
    lambda c,b,i: c.update(operation_id=c["build_operation_id"]), lambda c,b,i: b.pop("builder_identity"),
    lambda c,b,i: b.update(post_snapshot_boot_verified=True), lambda c,b,i: b.update(source_revision="f"*40),
    lambda c,b,i: b["host_ami_candidate"].update(bootstrap_sha256="0"*64),
    lambda c,b,i: i["images"].update(job="alpine:latest"), lambda c,b,i: i.update(local_only=True)])
def test_incomplete_substituted_or_already_qualified_inputs_refuse(inputs, change):
    config, build, images = inputs
    change(config, build, images)
    with pytest.raises((driver.CheckError, KeyError)):
        driver.source_binding(config, build, images)


@pytest.fixture
def pristine_root(tmp_path, inputs):
    config, build, images = inputs
    binding = driver.source_binding(config, build, images)
    instance_id = "i-00000000000000001"
    files = {"var/lib/adp-image-build/sanitized": "ssm-stopped-and-builder-state-removed\n",
             "sys/devices/virtual/dmi/id/board_asset_tag": instance_id,
             "etc/machine-id": "f" * 32 + "\n", "etc/ssh/ssh_host_ed25519_key.pub": "synthetic new public key",
             "var/lib/cloud/data/instance-id": instance_id,
             "usr/local/libexec/adp-job-host": (ROOT / "templates/job-user-data.sh.tftpl").read_text(),
             "usr/local/libexec/adp-job-images": (ROOT / "bootstrap/verify_images.py").read_text()}
    for name, value in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    (tmp_path / "var/lib/cloud/instances" / instance_id).mkdir(parents=True)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return types.SimpleNamespace(returncode=1 if args[1] == "is-enabled" else 3,
                                     stdout=b"masked\n" if args[1] == "is-enabled" else b"inactive\n")
    return binding, tmp_path, run, calls


def test_pristine_accepts_new_machine_keys_cloud_state_without_mutation(pristine_root):
    binding, root, run, calls = pristine_root
    result = host.pristine(binding, root, run)
    assert result["scrub_marker_verified"] and result["builder_residue_absent"]
    assert calls == [["systemctl", "is-enabled", "amazon-ssm-agent.service"],
                     ["systemctl", "is-active", "amazon-ssm-agent.service"]]


@pytest.mark.parametrize("residue", ["root/.aws", "root/.docker", "home/ec2-user/.aws", "home/ec2-user/.docker",
    "var/lib/amazon/ssm", "var/log/amazon/ssm", "etc/amazon/ssm/amazon-ssm-agent.json",
    "run/adp-gitlab-image-builder", "tmp/adp-job-host-runtime.json", "run/adp-job-ready",
    "root/.ssh/authorized_keys", "home/ec2-user/.ssh/authorized_keys"])
def test_pristine_refuses_residue_without_cleaning_it(pristine_root, residue):
    binding, root, run, calls = pristine_root
    path = root / residue
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("synthetic retained credential or identity")
    with pytest.raises(host.CheckError):
        host.pristine(binding, root, run)
    assert path.read_text() == "synthetic retained credential or identity"
    assert all(args[1].startswith("is-") for args in calls)


@pytest.mark.parametrize("change", ["marker", "machine", "hostkey", "cloud", "ssm"])
def test_pristine_refuses_fabricated_marker_reused_identity_or_active_ssm(pristine_root, change):
    binding, root, run, _ = pristine_root
    if change == "marker":
        (root / "var/lib/adp-image-build/sanitized").write_text("pretend-clean")
    elif change == "machine":
        binding["builder_identity"]["machine_id_sha256"] = host.digest(root / "etc/machine-id")
    elif change == "hostkey":
        binding["builder_identity"]["ssh_host_public_key_sha256"] = [host.digest(root / "etc/ssh/ssh_host_ed25519_key.pub")]
    elif change == "cloud":
        (root / "var/lib/cloud/instances/i-00000000000000002").mkdir()
    else:
        run = lambda *a,**k: types.SimpleNamespace(stdout=b"active\n", returncode=0)
    with pytest.raises(host.CheckError):
        host.pristine(binding, root, run)


@pytest.fixture
def records(inputs):
    binding = driver.source_binding(*inputs)
    instance = {"InstanceId": "i-00000000000000001", "LaunchTime": datetime.fromtimestamp(100, timezone.utc)}
    common = {"schema_version": 1, "binding_sha256": binding["binding_sha256"], "operation_id": binding["operation_id"],
              "source_revision": binding["source_revision"], "instance_id": instance["InstanceId"],
              "boot_id": "00000000-0000-4000-8000-000000000010", "status": "passed"}
    pristine = {"instance_id": instance["InstanceId"], "machine_id_sha256": "f"*64,
                "ssh_host_public_key_sha256": ["0"*64], **dict.fromkeys(["scrub_marker_verified", "builder_residue_absent",
                "ssm_masked_inactive", "cloud_instance_is_current", "admission_closed"], True)}
    rounds = [{"stage": stage, "actual_helper_cache_init": "pass", "job_volume_writes": "pass", "static_ci_helper": "pass",
               "uid": 10001, "capabilities": "none", "network": "none", "live_gitlab_transfers_verified": False,
               **dict.fromkeys(["exact_local_digests_verified", "firewall_verified", "admission_closed", "no_new_privileges"], True)}
              for stage in ("after_boot", "after_docker_restart")]
    rows = [{**common, "stage": "pristine", "observed_at_unix_ns": 110*10**9, "data": pristine},
            {**common, "stage": "complete", "observed_at_unix_ns": 120*10**9,
             "data": {"rounds": rounds, "post_snapshot_boot_verified": True, "live_qualified": False,
                      "docker_engine_version": "25.0.18"}}]
    return binding, instance, rows


def encoded_console(rows):
    return "\n".join(driver.PREFIX + base64.b64encode(json.dumps(row).encode()).decode() for row in rows)


def test_console_merge_and_complete_proof_require_both_stages(records):
    binding, instance, rows = records
    parsed = driver.parse_records(encoded_console(rows), binding, instance["InstanceId"])
    assert driver.merge_records(parsed, parsed) == parsed
    proof = driver.final_proof(parsed, instance, binding, datetime.fromtimestamp(121, timezone.utc))
    assert proof["post_snapshot_boot_verified"] is True and proof["live_qualified"] is False
    with pytest.raises(driver.CheckError):
        driver.final_proof(parsed[1:], instance, binding, datetime.fromtimestamp(121, timezone.utc))


@pytest.mark.parametrize("field,value", [("source_revision", "f"*40), ("instance_id", "i-00000000000000009"),
                                         ("operation_id", "00000000-0000-4000-8000-000000000009"), ("binding_sha256", "0"*64)])
def test_foreign_or_replayed_console_record_refuses(records, field, value):
    binding, instance, rows = records
    rows[1][field] = value
    with pytest.raises(driver.CheckError):
        driver.parse_records(encoded_console(rows), binding, instance["InstanceId"])


@pytest.mark.parametrize("change", [lambda r:r[1].update(observed_at_unix_ns=99*10**9),
    lambda r:r[1].update(boot_id="00000000-0000-4000-8000-000000000011"),
    lambda r:r[1]["data"].update(rounds=r[1]["data"]["rounds"][:1]),
    lambda r:r[1]["data"]["rounds"][1].update(exact_local_digests_verified=False),
    lambda r:r[1]["data"].update(live_qualified=True), lambda r:r[1].update(status="failed")])
def test_missing_restart_wrong_timing_or_live_claim_never_passes(records, change):
    binding, instance, rows = records
    change(rows)
    with pytest.raises(driver.CheckError):
        driver.final_proof(rows, instance, binding, datetime.fromtimestamp(121, timezone.utc))


def test_conflicting_or_truncated_terminal_records_refuse(records):
    binding, instance, rows = records
    altered = copy.deepcopy(rows[1]); altered["status"] = "failed"
    with pytest.raises(driver.CheckError):
        driver.merge_records(rows, [altered])
    with pytest.raises(ValueError):
        driver.parse_records(driver.PREFIX + "broken!", binding, instance["InstanceId"])


def test_sdk_console_decoding_is_not_applied_twice(records):
    from botocore.handlers import decode_console_output
    binding, instance, rows = records
    response = {"Output": base64.b64encode(encoded_console(rows).encode()).decode()}
    decode_console_output(response)
    assert driver.parse_records(response["Output"], binding, instance["InstanceId"]) == rows


def test_ambiguous_launch_is_not_claimed_absent_or_replayed(inputs):
    ec2 = types.SimpleNamespace(describe_instances=lambda **kw: {"Reservations": []})
    with pytest.raises(driver.CheckError, match="ambiguous"):
        driver.cleanup(ec2, inputs[0], {}, {"status": "launch_requested"})


def test_cleanup_refuses_multiple_instances_before_any_delete(inputs):
    ec2 = types.SimpleNamespace(describe_instances=lambda **kw: {"Reservations": [{"Instances": [{}, {}]}]})
    with pytest.raises(driver.CheckError, match="ambiguous"):
        driver.cleanup(ec2, inputs[0], {}, {})


def test_private_plan_hash_and_file_mode_gate(tmp_path):
    path = tmp_path / "plan.json"
    driver.retain(path, {"bound": True})
    assert driver.private_json(path, driver.sha(path.read_bytes())) == {"bound": True}
    with pytest.raises(driver.CheckError):
        driver.private_json(path, "0" * 64)
    path.chmod(0o644)
    with pytest.raises(driver.CheckError):
        driver.private_json(path)


class FakeEc2:
    """Only provider fixtures; records every possible cleanup mutation."""
    def __init__(self, config):
        self.config, self.deleted, self.persisted = config, [], []
        self.user_data, self.launches, self.execution_path = "reviewed user data", [], None
        self.instance = {"InstanceId": "i-00000000000000001", "ImageId": config["ami_id"],
                         "ClientToken": config["operation_id"], "InstanceType": "t3.large",
                         "Tags": [{"Key": k, "Value": v} for k, v in driver.tags(config).items()],
                         "VpcId": config["vpc_id"], "SubnetId": config["subnet_id"],
                         "SecurityGroups": [{"GroupId": config["security_group_id"]}], "NetworkInterfaces": [{}],
                         "MetadataOptions": {"HttpTokens": "required", "HttpProtocolIpv6": "disabled", "HttpPutResponseHopLimit": 1},
                         "State": {"Name": "running"}, "LaunchTime": datetime.fromtimestamp(100, timezone.utc),
                         "BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": {
                             "VolumeId": "vol-00000001", "DeleteOnTermination": True}}]}
        self.volume = {"VolumeId": "vol-00000001", "Encrypted": True, "Size": 40, "SnapshotId": "snap-00000001",
                       "Tags": self.instance["Tags"], "Attachments": [{"InstanceId": self.instance["InstanceId"], "Device": "/dev/xvda"}]}

    def describe_instances(self, **kwargs):
        return {"Reservations": [{"Instances": [copy.deepcopy(self.instance)]}]}

    def describe_instance_attribute(self, **kwargs):
        return {"UserData": {"Value": base64.b64encode(self.user_data.encode()).decode()}}

    def describe_volumes(self, **kwargs):
        if "Filters" in kwargs:
            return {"Volumes": [] if self.deleted else [self.volume]}
        if self.deleted:
            error = RuntimeError("synthetic volume absent")
            error.response = {"Error": {"Code": "InvalidVolume.NotFound"}}
            raise error
        return {"Volumes": [copy.deepcopy(self.volume)]}

    def terminate_instances(self, **kwargs):
        if self.execution_path:
            receipt = driver.private_json(self.execution_path)
            assert receipt["instance_id"] == self.instance["InstanceId"] and receipt["volume_id"] == "vol-00000001"
        else:
            assert self.persisted, "exact instance/volume must be durable before deleting"
        self.deleted.append(kwargs)
        self.instance["State"]["Name"] = "terminated"
        self.instance.pop("BlockDeviceMappings")
        self.instance.pop("NetworkInterfaces")
        self.instance.pop("SecurityGroups")

    def get_waiter(self, name):
        assert name in ("instance_terminated", "instance_running")
        return types.SimpleNamespace(wait=lambda **kwargs: None)

    def run_instances(self, **kwargs):
        self.launches.append(kwargs)
        self.user_data = kwargs["UserData"]
        return {"Instances": [copy.deepcopy(self.instance)]}

    def get_console_output(self, **kwargs):
        return {"InstanceId": self.instance["InstanceId"], "Output": encoded_console(self.rows),
                "Timestamp": datetime.fromtimestamp(121, timezone.utc),
                "ResponseMetadata": {"RequestId": "00000000-0000-4000-8000-000000000020", "HTTPStatusCode": 200}}


def cleanup_plan():
    return {"launch": {"UserData": "reviewed user data"}, "preflight": {"ami": {
        "BlockDeviceMappings": [{"Ebs": {"SnapshotId": "snap-00000001"}}]}}}


def test_cleanup_removes_only_bound_instance_and_automatic_root_disk(inputs):
    config = inputs[0]
    ec2, receipt = FakeEc2(config), {}
    result = driver.cleanup(ec2, config, cleanup_plan(), receipt, lambda: ec2.persisted.append(copy.deepcopy(receipt)))
    assert ec2.deleted == [{"InstanceIds": ["i-00000000000000001"]}]
    assert ec2.persisted == [{"instance_id": "i-00000000000000001", "volume_id": "vol-00000001"}]
    assert result["instance_terminated"] and result["volumes_absent"]
    # A controller interruption after termination can reconcile the original disk.
    assert driver.cleanup(ec2, config, cleanup_plan(), receipt)["volumes_absent"]


@pytest.mark.parametrize("change", [lambda e:e.instance.update(IamInstanceProfile={"Arn": "admin"}),
    lambda e:e.instance.update(PublicIpAddress="203.0.113.7"), lambda e:e.instance.update(KeyName="unexpected-key"),
    lambda e:e.instance.update(Tags=[]), lambda e:e.instance.update(ClientToken="another-operation"),
    lambda e:e.instance.update(SubnetId="subnet-ffffffff"), lambda e:e.volume.update(Tags=[]),
    lambda e:e.volume.update(SnapshotId="snap-ffffffff"), lambda e:e.volume.update(Encrypted=False),
    lambda e:e.instance["BlockDeviceMappings"][0]["Ebs"].update(DeleteOnTermination=False)])
def test_cleanup_refuses_changed_instance_or_disk_ownership(inputs, change):
    ec2 = FakeEc2(inputs[0])
    change(ec2)
    with pytest.raises(driver.CheckError):
        driver.cleanup(ec2, inputs[0], cleanup_plan(), {}, lambda: ec2.persisted.append(True))
    assert ec2.deleted == []


@pytest.mark.parametrize("change", [lambda r:r["ResponseMetadata"].pop("RequestId"),
    lambda r:r["ResponseMetadata"].update(HTTPStatusCode=403), lambda r:r.update(InstanceId="i-foreign"),
    lambda r:r.update(Timestamp=datetime.fromtimestamp(130, timezone.utc)),
    lambda r:r.update(Timestamp=datetime.fromtimestamp(99, timezone.utc)), lambda r:r.pop("Timestamp")])
def test_provider_envelope_refuses_missing_request_identity_or_future_stale_time(records, change):
    _, instance, rows = records
    response = {"InstanceId": instance["InstanceId"], "Output": encoded_console(rows),
                "Timestamp": datetime.fromtimestamp(121, timezone.utc),
                "ResponseMetadata": {"RequestId": "00000000-0000-4000-8000-000000000020", "HTTPStatusCode": 200}}
    change(response)
    with pytest.raises(driver.CheckError):
        driver.console_envelope(response, instance, datetime.fromtimestamp(122, timezone.utc))


def test_original_backend_must_own_exact_selected_security_group(inputs):
    config = inputs[0]
    state = {"lineage": "synthetic", "serial": 1, "outputs": {"builder_security_group_id": {"value": config["security_group_id"]}},
             "resources": [{"mode": "managed", "type": "aws_security_group", "name": "image_builder", "instances": [
                 {"attributes": {"id": config["security_group_id"], "vpc_id": config["vpc_id"]}}]}]}
    session = types.SimpleNamespace(client=lambda *a,**k: types.SimpleNamespace(
        get_object=lambda **kw: {"Body": io.BytesIO(json.dumps(state).encode())}))
    assert driver.backend_readback(session, config)["builder_security_group_id"] == config["security_group_id"]
    state["resources"][0]["instances"][0]["attributes"]["id"] = "sg-ffffffff"
    with pytest.raises(driver.CheckError, match="original_state"):
        driver.backend_readback(session, config)


@pytest.mark.parametrize("becomes_ready", [True, False])
def test_daemon_wait_is_bounded_readonly_without_healing(becomes_ready):
    elapsed, calls = [0], []
    def run(args, **kwargs):
        calls.append(args)
        return types.SimpleNamespace(returncode=0 if becomes_ready and elapsed[0] >= 4 else 3)
    def sleep(seconds): elapsed[0] += seconds
    if becomes_ready:
        host.wait_for_daemons(run, lambda: elapsed[0], sleep)
        assert elapsed[0] == 4
    else:
        with pytest.raises(host.CheckError, match="startup_timeout"):
            host.wait_for_daemons(run, lambda: elapsed[0], sleep)
        assert elapsed[0] == 90
    assert all(args[1] in ("is-active", "--network-verify") for args in calls)


@pytest.fixture
def execution(tmp_path, inputs, records, monkeypatch):
    config, build, images = inputs
    binding, _, rows = records
    ec2 = FakeEc2(config)
    ec2.rows = rows
    proof = {"backend": {"sha256": "f"*64, "lineage": "synthetic", "serial": 1},
             "ami": {"BlockDeviceMappings": [{"Ebs": {"SnapshotId": "snap-00000001"}}]},
             "builder_security_group": {"GroupId": config["security_group_id"], "IpPermissions": []}}
    plan = {"config": config, "binding": binding, "build_receipt": build, "images_receipt": images,
            "launch": driver.launch_request(config, driver.user_data(binding)), "preflight": proof,
            "expires_at": datetime.fromtimestamp(10000, timezone.utc).isoformat(),
            "sources": {name: driver.sha((ROOT/name).read_bytes()) for name in driver.SOURCES}}
    path = tmp_path / "plan.private.json"
    driver.retain(path, plan)
    ec2.execution_path = tmp_path / "execution.private.json"
    monkeypatch.setattr(driver, "verify_source_checkout", lambda config: None)
    monkeypatch.setattr(driver, "preflight", lambda *a,**k: copy.deepcopy(proof))
    monkeypatch.setattr(driver, "now", lambda: datetime.fromtimestamp(122, timezone.utc))
    args = types.SimpleNamespace(plan=path, plan_sha256=driver.sha(path.read_bytes()), cleanup=False)
    session = types.SimpleNamespace(client=lambda name: ec2)
    return args, session, ec2, proof


def test_execute_validates_host_then_cleans_and_rechecks_retention(execution):
    args, session, ec2, _ = execution
    driver.execute(args, session)
    receipt = driver.private_json(ec2.execution_path)
    assert len(ec2.launches) == len(ec2.deleted) == 1
    assert receipt["status"] == "post_snapshot_verified" and receipt["post_snapshot_boot_verified"] is True
    assert receipt["retained_ami_snapshot_foundation_verified"] is True and receipt["live_qualified"] is False
    with pytest.raises(driver.CheckError, match="execution_exists"):
        driver.execute(args, session)
    assert len(ec2.launches) == 1


def test_execute_failed_host_still_cleans_without_promoting(execution):
    args, session, ec2, _ = execution
    ec2.rows[1]["status"] = "failed"
    with pytest.raises(driver.CheckError, match="did_not_complete"):
        driver.execute(args, session)
    receipt = driver.private_json(ec2.execution_path)
    assert len(ec2.deleted) == 1 and receipt["post_snapshot_boot_verified"] is False
    assert receipt["failure"]["reason"] == "host_check_failed"


def test_changed_retained_security_group_after_cleanup_fails_receipt(execution, monkeypatch):
    args, session, ec2, proof = execution
    calls = []
    def preflight(*a, **kwargs):
        calls.append(True)
        result = copy.deepcopy(proof)
        if len(calls) > 1:
            result["builder_security_group"]["IpPermissions"] = [{"IpProtocol": "-1"}]
        return result
    monkeypatch.setattr(driver, "preflight", preflight)
    with pytest.raises(driver.CheckError):
        driver.execute(args, session)
    receipt = driver.private_json(ec2.execution_path)
    assert receipt["post_snapshot_boot_verified"] is False and "retained_ami_snapshot_foundation_verified" not in receipt
    assert receipt["cleanup_error"]["reason"] == "retained_security_group_changed"


def test_cleanup_only_never_promotes_an_unvalidated_host_claim(execution):
    args, session, ec2, _ = execution
    args.cleanup = True
    ec2.user_data = driver.private_json(args.plan)["launch"]["UserData"]
    driver.retain(ec2.execution_path, {"status": "failed_inspect_retained_evidence", "host_proof": {"forged": True},
        "plan_sha256": args.plan_sha256, "operation_id": ec2.config["operation_id"],
        "instance_id": ec2.instance["InstanceId"], "volume_id": "vol-00000001", "live_qualified": False})
    driver.execute(args, session)
    receipt = driver.private_json(ec2.execution_path)
    assert receipt["status"] == "cleanup_verified" and receipt["post_snapshot_boot_verified"] is False
    assert ec2.launches == [] and len(ec2.deleted) == 1
