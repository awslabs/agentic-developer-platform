"""Guest bytes drive image delivery; commits, working overlays and dates do not."""

import copy
import json
import os
import shutil
import subprocess
import zipfile

import pytest
import yaml

from image_source_fixtures import ROOT, SOURCE, commit, git, source_repo, source_tree

ACCOUNT = "000000000000"
AMI = "ami-0123456789abcdef0"
MISSING = "f" * 40


@pytest.fixture
def repo(tmp_path):
    return source_repo(tmp_path / "repo")


def decision(repo, *, recorded=None, tagged=True):
    current = git(repo, "rev-parse", "HEAD")
    recorded = recorded or current
    tags = {
        "adp:component": "dev-box", "adp:environment": "dev",
        "adp:image-builder": "adp-dev-dev-box-image", "adp:image-revision": "base-r1-crew-r1",
        "adp:source-revision": recorded, "adp:profile-revision": "r1",
    }
    if tagged:
        tags[SOURCE.TAG] = SOURCE.archived_fingerprint(repo, current)
    image = {"ImageId": AMI, "OwnerId": ACCOUNT, "State": "available", "Public": False,
             "Tags": [{"Key": key, "Value": value} for key, value in tags.items()]}
    args = {"root": repo, "source": current, "account": ACCOUNT, "environment": "dev", "image_id": AMI,
            "revision": "base-r1-crew-r1", "image_source": recorded, "profile": "r1"}
    return image, args


def test_committed_archive_matches_extracted_source_and_ignores_dates_and_private_overlays(repo, tmp_path):
    revision = git(repo, "rev-parse", "HEAD")
    expected = SOURCE.archived_fingerprint(repo, revision)
    archive = tmp_path / "source.zip"
    git(repo, "archive", "--format=zip", f"--output={archive}", revision)
    checkout = tmp_path / "codebuild"
    # CodeBuild extracts Git's source zip, including executable mode metadata.
    with zipfile.ZipFile(archive) as zipped:
        zipped.extractall(checkout)
        for info in zipped.infolist():
            if not info.is_dir():
                (checkout / info.filename).chmod(((info.external_attr >> 16) & 0o777) or 0o644)
    assert SOURCE.directory_fingerprint(checkout) == expected
    for path in checkout.rglob("*"):
        os.utime(path, (1, 1))
    assert SOURCE.directory_fingerprint(checkout) == expected
    (repo / SOURCE.MODULE / "image/restore_crew_host.py").write_text("uncommitted overlay")
    (repo / "private-config.json").write_text("untracked private overlay")
    assert SOURCE.archived_fingerprint(repo, revision) == expected


@pytest.mark.parametrize("path", [
    f"{SOURCE.MODULE}/image/restore_crew_host.py",
    f"{SOURCE.MODULE}/image/renew_crew_lease.py",
    f"{SOURCE.MODULE}/image/crew-bundle.pins",
    f"{SOURCE.MODULE}/image/buildspec.yml",
    f"{SOURCE.MODULE}/scripts/build-crew-bundle.sh",
    f"{SOURCE.AGENT}/src/complex-task-chat/crew-dashboard-custody.ts",
    f"{SOURCE.AGENT}/kirocrew-clients/package-lock.json",
    "modules/gateway/cli/adp", "modules/gateway/cli/new-asset.txt",
    "modules/agent-factory/rules/new-rule.md",
])
def test_changed_guest_input_rebuilds(repo, path):
    image, args = decision(repo)
    target = repo / path
    with target.open("a") as stream:
        stream.write("\n# changed source\n")
    args["source"] = commit(repo)
    assert SOURCE.image_decision(image, **args) == "build"


@pytest.mark.parametrize("change", ["mode", "rename", "delete"])
def test_file_names_modes_and_removal_change_digest(repo, change):
    image, args = decision(repo)
    path = repo / SOURCE.MODULE / "image/restore_crew_host.py"
    if change == "mode":
        path.chmod(0o755)
    elif change == "rename":
        path.rename(path.with_name("renamed.py"))
    else:
        path.unlink()
    args["source"] = commit(repo)
    assert SOURCE.image_decision(image, **args) == "build"


@pytest.mark.parametrize("tagged", [False, True])
def test_gateway_server_only_commit_reuses_proven_guest_inputs(repo, tagged):
    image, args = decision(repo, tagged=tagged)
    server = repo / "modules/gateway/src/server.py"
    server.parent.mkdir(parents=True)
    server.write_text("unrelated gateway change")
    args["source"] = commit(repo)
    assert args["source"] != args["image_source"]
    assert SOURCE.image_decision(image, **args) == "reuse"


def test_tagged_image_does_not_require_legacy_history(repo):
    image, args = decision(repo, recorded=MISSING)
    assert SOURCE.image_decision(image, **args) == "reuse"
    image["Tags"] = [tag for tag in image["Tags"] if tag["Key"] != SOURCE.TAG]
    assert SOURCE.image_decision(image, **args) == "build"


@pytest.mark.parametrize("field,value", [("ImageId", "ami-11111111111111111"), ("OwnerId", "111111111111"),
                                         ("State", "pending"), ("Public", True)])
def test_foreign_or_unavailable_ami_refuses_rebuild(repo, field, value):
    image, args = decision(repo)
    image[field] = value
    with pytest.raises(ValueError, match="ownership or availability"):
        SOURCE.image_decision(image, **args)


@pytest.mark.parametrize("tag", ["adp:component", "adp:environment", "adp:image-builder", "adp:image-revision",
                                 "adp:source-revision", "adp:profile-revision", SOURCE.TAG])
def test_mismatched_ownership_pins_or_malformed_digest_refuse(repo, tag):
    image, args = decision(repo)
    next(item for item in image["Tags"] if item["Key"] == tag)["Value"] = "mismatched"
    with pytest.raises(ValueError):
        SOURCE.image_decision(image, **args)


def test_duplicate_tags_and_invalid_source_pin_refuse(repo):
    image, args = decision(repo)
    image["Tags"].append(copy.copy(image["Tags"][0]))
    with pytest.raises(ValueError, match="tags or release pins"):
        SOURCE.image_decision(image, **args)
    image, args = decision(repo)
    args["image_source"] = "HEAD"
    with pytest.raises(ValueError, match="source pin"):
        SOURCE.image_decision(image, **args)


def test_verified_base_ami_rebuilds_even_with_stale_profile_parameter(repo):
    image, args = decision(repo)
    image["Tags"] = [tag for tag in image["Tags"] if tag["Key"] != "adp:profile-revision"]
    next(tag for tag in image["Tags"] if tag["Key"] == "adp:image-revision")["Value"] = "base-r1"
    args["revision"] = "base-r1"
    assert SOURCE.image_decision(image, **args) == "build"


@pytest.mark.parametrize("root", SOURCE.INPUTS)
def test_missing_dependency_root_never_weakens_digest(repo, root):
    path = repo / root
    shutil.rmtree(path) if path.is_dir() else path.unlink()
    with pytest.raises(ValueError, match="incomplete"):
        SOURCE.directory_fingerprint(repo)
    revision = commit(repo)
    with pytest.raises(ValueError, match="incomplete|unavailable"):
        SOURCE.archived_fingerprint(repo, revision)


def test_changed_source_roots_and_symlinks_fail_closed(repo):
    pins = repo / SOURCE.MODULE / "image/crew-bundle.pins"
    original = pins.read_text()
    pins.write_text(original.replace(f"AGENT_DIR={SOURCE.AGENT}", "AGENT_DIR=other"))
    with pytest.raises(ValueError, match="source roots"):
        SOURCE.directory_fingerprint(repo)
    pins.write_text(original)
    (pins.parent / "alias").symlink_to(pins.name)
    with pytest.raises(ValueError, match="link"):
        SOURCE.directory_fingerprint(repo)
    with pytest.raises(ValueError, match="link"):
        SOURCE.archived_fingerprint(repo, commit(repo))


@pytest.mark.parametrize("spec,phase", [("bundle-buildspec.yml", "pre_build"), ("buildspec.yml", "build")])
@pytest.mark.parametrize("case", ["matching", "changed", "slim", "missing-expected"])
def test_both_build_contexts_verify_complete_source_before_building(tmp_path, spec, phase, case):
    root = source_tree(tmp_path / "source")
    expected = SOURCE.directory_fingerprint(root)
    if case == "changed":
        (root / SOURCE.MODULE / "image/restore_crew_host.py").write_text("modified")
    if case == "slim":
        shutil.rmtree(root / SOURCE.AGENT)
    build_env = tmp_path / "build.env"
    build_env.write_text("")
    buildspec = yaml.safe_load((ROOT / SOURCE.MODULE / "image" / spec).read_text())
    command = buildspec["phases"][phase]["commands"][0].replace("/tmp/build.env", str(build_env))
    # Execute the entire verification prefix; no network/install/Packer step.
    boundary = '        [ -n "$BUNDLE_REVISION" ]' if phase == "pre_build" else '        cd "$CODEBUILD_SRC_DIR'
    boundary = boundary.strip()
    command = command.split(boundary, 1)[0]
    env = {**os.environ, "CODEBUILD_SRC_DIR": str(root), "ADP_SOURCE_SHA": "a" * 40,
           "ADP_DEV_BOX_GUEST_SOURCE_SHA256": expected}
    if case == "missing-expected":
        del env["ADP_DEV_BOX_GUEST_SOURCE_SHA256"]
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, env=env)
    assert (result.returncode == 0) == (case == "matching"), result.stderr


def test_decision_cli_reads_exact_image_and_refuses_ambiguous_read(repo, tmp_path):
    image, args = decision(repo)
    binary = tmp_path / "aws"
    binary.write_text('#!/usr/bin/env python3\nimport os,sys\n'
                      f'assert sys.argv[1:] == ["ec2", "describe-images", "--region", "us-east-1", "--image-ids", "{AMI}", "--output", "json"]\n'
                      'print(os.environ["IMAGE_JSON"])\n')
    binary.chmod(0o755)
    flags = {"root": repo, "source": args["source"], "account": ACCOUNT, "environment": "dev", "region": "us-east-1",
             "image-id": AMI, "image-revision": args["revision"], "image-source": args["image_source"], "profile": "r1"}
    command = ["python3", str(ROOT / SOURCE.MODULE / "scripts/image_source.py"), "decision"]
    for name, value in flags.items():
        command.extend(["--" + name, str(value)])
    for images, code in [([image], 0), ([], 1), ([image, image], 1)]:
        env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "IMAGE_JSON": json.dumps({"Images": images})}
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        assert result.returncode == code, result.stderr
        assert result.stdout == ("reuse\n" if code == 0 else "")


@pytest.mark.parametrize("case", ["matching", "digest", "owner", "public", "source"])
def test_image_builder_propagates_committed_fingerprint_and_verifies_produced_ami(repo, tmp_path, case):
    runner = repo / "platform/scripts/codebuild-run.sh"
    runner.parent.mkdir(parents=True)
    runner.write_text('''python3 - "$@" <<'PY'
import json, os, sys
assert os.environ['ADP_RELEASE_BUILD'] == 'true'
assert os.environ['SOURCE_SHA'] == os.environ['EXPECTED_SOURCE']
assert 'name=ADP_DEV_BOX_GUEST_SOURCE_SHA256,value='+os.environ['EXPECTED_DIGEST']+',type=PLAINTEXT' in sys.argv
with open(os.environ['BUILD_RECEIPT'], 'w') as stream:
    json.dump({'archive': True, 'source': os.environ['SOURCE_SHA'], 'args': sys.argv[1:]}, stream)
PY
''')
    revision = commit(repo)
    image, _ = decision(repo)
    if case in ("owner", "public"):
        image["OwnerId" if case == "owner" else "Public"] = "111111111111" if case == "owner" else True
    if case == "digest":
        next(tag for tag in image["Tags"] if tag["Key"] == SOURCE.TAG)["Value"] = "d" * 64
    binary = tmp_path / "aws"
    binary.write_text('''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if args[:2] == ['sts', 'get-caller-identity']:
    print('000000000000')
elif args[:2] == ['ssm', 'get-parameter']:
    key = args[args.index('--name')+1].rsplit('/', 1)[1]
    print({'image-builder-project': 'adp-dev-dev-box-image', 'image-id': 'ami-0123456789abcdef0',
           'image-source-revision': os.environ['PUBLISHED_SOURCE']}[key])
elif args[:2] == ['ec2', 'describe-images']:
    assert args[args.index('--image-ids')+1] == 'ami-0123456789abcdef0'
    print(os.environ['IMAGE_JSON'])
else:
    raise AssertionError(args)
''')
    binary.chmod(0o755)
    receipt = tmp_path / "build-receipt.json"
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "EXPECTED_SOURCE": revision,
           "EXPECTED_DIGEST": SOURCE.archived_fingerprint(repo, revision), "BUILD_RECEIPT": str(receipt),
           "PUBLISHED_SOURCE": MISSING if case == "source" else revision, "IMAGE_JSON": json.dumps({"Images": [image]})}
    # A dirty checkout must not change the digest supplied to the canonical builder.
    (repo / SOURCE.MODULE / "image/restore_crew_host.py").write_text("dirty runtime overlay")
    result = subprocess.run(["bash", str(repo / SOURCE.MODULE / "scripts/build-dev-box-image.sh")],
                            env=env, capture_output=True, text=True)
    assert receipt.exists(), result.stderr
    assert (result.returncode == 0) == (case == "matching"), result.stderr


@pytest.mark.parametrize("matching", [False, True])
def test_image_build_refuses_bundle_from_different_source(tmp_path, matching):
    spec = yaml.safe_load((ROOT / SOURCE.MODULE / "image/buildspec.yml").read_text())
    command = next(line.strip() for line in spec["phases"]["pre_build"]["commands"][0].splitlines()
                   if line.strip().startswith("python3 -c "))
    manifest = tmp_path / "profile.json"
    source, digest = "a" * 40, "b" * 64
    manifest.write_text(json.dumps({"revision": "crew-r1", "bundle_sha256": digest,
                                    "source_revision": source if matching else MISSING}))
    command = command.replace("/tmp/crew-inputs/profile.json", '"$TEST_MANIFEST"')
    env = {**os.environ, "TEST_MANIFEST": str(manifest), "PROFILE_REVISION": "crew-r1", "BUNDLE_SHA": digest,
           "ADP_SOURCE_SHA": source}
    result = subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True)
    assert (result.returncode == 0) is matching, result.stderr


@pytest.mark.parametrize("name", ["base.pkr.hcl", "crew.pkr.hcl"])
def test_packer_records_verified_content_without_changing_ownership_tags(name):
    import re

    source = (ROOT / SOURCE.MODULE / "image" / name).read_text()
    assert re.search(r'"adp:guest-source-sha256"\s*= var.guest_source_sha256', source)
    assert 'can(regex("^[0-9a-f]{64}$", var.guest_source_sha256))' in source
    assert 'tags = merge(local.builder_tags, {' in source
