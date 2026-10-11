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
