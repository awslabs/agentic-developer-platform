import json
import os

import pytest

from workspace_provisioning.planning_boundary import (
    snapshot,
    verify_pre_init,
    archive_preparation,
)
from workspace_provisioning.terraform import (
    copy_source,
    workspace_source,
    operation_directory,
)


@pytest.fixture
def preparation(tmp_path):
    identity = ("org", "workspace", "operation")
    directory = operation_directory(tmp_path, *identity, create=True)
    copy_source(directory / "module")
    (directory / "workspace.tfvars.json").write_text("{}")
    (directory / "review").mkdir()
    (directory / ".aws/cli/cache").mkdir(parents=True)
    (directory / ".aws/cli/cache/session.db").write_bytes(b"fixture cache")
    return tmp_path, identity, directory


def test_exact_pre_init_bytes_are_preserved_under_receipt(preparation):
    root, identity, directory = preparation
    entries = snapshot(directory)
    digest = verify_pre_init(entries, workspace_source())
    receipt = {
        "reauthorization_id": "fresh-decision",
        "proof": json.dumps(
            {
                "preparation_boundary": {
                    "kind": "before-terraform-init-v1",
                    "entries": entries,
                    "sha256": digest,
                }
            }
        ),
    }
    archive_preparation(root, identity, receipt)
    (archive,) = list(directory.parent.glob(directory.name + ".recovered-*"))
    assert snapshot(archive) == entries and not directory.exists()
    assert archive.stat().st_mode & 0o777 == 0o700
    created = operation_directory(root, *identity, create=True)
    assert not list(created.iterdir())
    with pytest.raises(ValueError):
        archive_preparation(root, identity, receipt)
    assert snapshot(archive) == entries


@pytest.mark.parametrize(
    "name",
    [
        "module/.terraform/terraform.tfstate",
        "review/workspace.tfplan",
        "module/terraform.tfstate",
        "module/extra.tf",
        "unknown",
    ],
)
def test_started_or_modified_preparation_cannot_be_recovered(preparation, name):
    _, _, directory = preparation
    target = directory / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("unreviewed")
    with pytest.raises(ValueError):
        verify_pre_init(snapshot(directory), workspace_source())


def test_changed_bytes_and_symlinks_refuse_archiving(preparation):
    root, identity, directory = preparation
    entries = snapshot(directory)
    receipt = {
        "reauthorization_id": "fresh-decision",
        "proof": json.dumps(
            {
                "preparation_boundary": {
                    "kind": "before-terraform-init-v1",
                    "entries": entries,
                }
            }
        ),
    }
    (directory / "workspace.tfvars.json").write_text('{"changed":true}')
    with pytest.raises(ValueError):
        archive_preparation(root, identity, receipt)
    assert directory.exists()
    os.symlink("/tmp", directory / "escape")
    with pytest.raises(ValueError):
        snapshot(directory)


@pytest.fixture
def incomplete_init(preparation):
    from workspace_provisioning.planning_boundary import inspection_documents

    root, identity, directory = preparation
    target = {
        "account_id": "111122223333",
        "aws_region": "us-east-1",
        "environment": "dev",
        "org_id": identity[0],
        "workspace_id": identity[1],
    }
    backend = {
        "bucket": "fixture-state",
        "region": "us-east-1",
        "lock_table": "fixture-lock",
    }
    config = {
        "bucket": backend["bucket"],
        "region": backend["region"],
        "dynamodb_table": backend["lock_table"],
        "encrypt": True,
        "key": "dev/modules/superplane-workspaces/v2/org/workspace/terraform.tfstate",
        "access_key": None,
        "secret_key": None,
    }
    (directory / "workspace.tfvars.json").write_text(json.dumps(target))
    metadata = directory / "module/.terraform/terraform.tfstate"
    metadata.parent.mkdir()
    metadata.write_text(
        json.dumps(
            {
                "version": 3,
                "terraform_version": "1.9.8",
                "backend": {"type": "s3", "config": config, "hash": 123},
            }
        )
    )
    provider = (
        metadata.parent
        / "providers/registry.terraform.io/hashicorp/tls/4.4.1/linux_amd64"
    )
    provider.mkdir(parents=True)
    (provider / "terraform-provider-tls_v4.4.1_x5").write_bytes(b"retained provider")
    (provider / "LICENSE.txt").write_text("retained license")
    return root, identity, directory, target, backend, inspection_documents(directory)


def test_incomplete_init_preserves_all_original_bytes(incomplete_init):
    from workspace_provisioning.planning_boundary import verify_incomplete_init

    root, identity, directory, target, backend, documents = incomplete_init
    entries = snapshot(directory)
    digest = verify_incomplete_init(
        entries, workspace_source(), documents, target=target, backend=backend
    )
    receipt = {
        "reauthorization_id": "separate-current-decision",
        "proof": json.dumps(
            {
                "preparation_boundary": {
                    "kind": "incomplete-provider-install-v1",
                    "entries": entries,
                    "sha256": digest,
                }
            }
        ),
    }
    archive_preparation(root, identity, receipt)
    (archive,) = directory.parent.glob(directory.name + ".recovered-*")
    assert snapshot(archive) == entries
    assert not directory.exists()
    assert not list(operation_directory(root, *identity, create=True).iterdir())


@pytest.mark.parametrize(
    "name",
    [
        "module/.terraform/providers/registry.terraform.io/hashicorp/aws",
        "module/.terraform/providers/registry.terraform.io/hashicorp/tls/4.4.1/linux_arm64/binary",
        "module/.terraform/environment",
        "module/terraform.tfstate",
        "module/terraform.tfstate.backup",
        "review/workspace.tfplan",
        "review/workspace-plan.json",
        "module/.terraform/modules/modules.json",
        "module/.terraform/providers/registry.terraform.io/hashicorp/tls/4.4.1/linux_amd64/extra",
        ".terraformrc",
    ],
)
def test_complete_or_uncertain_initialization_refuses(incomplete_init, name):
    from workspace_provisioning.planning_boundary import verify_incomplete_init

    _, _, directory, target, backend, documents = incomplete_init
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("uncertain output")
    with pytest.raises(ValueError):
        verify_incomplete_init(
            snapshot(directory),
            workspace_source(),
            documents,
            target=target,
            backend=backend,
        )


@pytest.mark.parametrize(
    "change", ["target", "bucket", "hash", "source", "credentials", "state"]
)
def test_initialized_binding_refuses_drift(incomplete_init, change):
    from workspace_provisioning.planning_boundary import (
        inspection_documents,
        verify_incomplete_init,
    )

    _, _, directory, target, backend, documents = incomplete_init
    if change == "target":
        documents["target"]["workspace_id"] = "other"
    elif change == "bucket":
        backend["bucket"] = "other-state"
    elif change == "hash":
        documents["module/.terraform/terraform.tfstate"] += " "
    elif change == "source":
        (directory / "module/main.tf").write_text("changed recipe")
    else:
        path = directory / "module/.terraform/terraform.tfstate"
        metadata = json.loads(path.read_text())
        if change == "credentials":
            metadata["backend"]["config"]["secret_key"] = "must-never-log"
        else:
            metadata["resources"] = [{"type": "aws_eks_cluster"}]
        path.write_text(json.dumps(metadata))
        with pytest.raises(ValueError):
            inspection_documents(directory)
        return
    with pytest.raises(ValueError):
        verify_incomplete_init(
            snapshot(directory),
            workspace_source(),
            documents,
            target=target,
            backend=backend,
        )
