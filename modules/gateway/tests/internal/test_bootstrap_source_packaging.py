"""The exact app-owned qualification is available in an isolated image layout."""

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest


def test_staged_qualification_works_without_repository_paths(tmp_path):
    gateway = Path(__file__).resolve().parents[2]
    subprocess.run([str(gateway / "scripts/stage-contracts.sh")], check=True, capture_output=True)
    target = tmp_path / "image/src/shared/domain_bootstrap_boundary.py"
    target.parent.mkdir(parents=True)
    shutil.copyfile(gateway / "src/shared/domain_bootstrap_boundary.py", target)
    contract = tmp_path / "image/contracts/superplane-bootstrap-qualification.json"
    contract.parent.mkdir()
    shutil.copyfile(gateway / "contracts/superplane-bootstrap-qualification.json", contract)
    spec = importlib.util.spec_from_file_location("isolated_bootstrap_boundary", target)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    image = "qualified@sha256:9fd2a13be7c5e147fe00cf5433fcd792ab751d27cd5ce86206c1d9bc326212bb"
    source = module.qualified_source(image)
    assert source["revision"] == "61fcfc098e6e110411402342fcfc3a3531130d21"
    assert len(source["hashes"]) == 24
    assert source["cleanup_acquisition_prefix"] is True
    assert source["precomponent_permission_refusal"] is True
    assert module.qualified_source("qualified@sha256:" + "a" * 64) is None
    contract.write_text(contract.read_text() + " ")
    with pytest.raises(ValueError, match="manifest changed"):
        module.qualified_source(image)


def test_management_qualification_is_staged_and_does_not_qualify_acquisition(tmp_path):
    gateway = Path(__file__).resolve().parents[2]
    subprocess.run([str(gateway / "scripts/stage-contracts.sh")], check=True, capture_output=True)
    target = tmp_path / "image/src/shared/domain_bootstrap_boundary.py"
    target.parent.mkdir(parents=True)
    shutil.copyfile(gateway / "src/shared/domain_bootstrap_boundary.py", target)
    contract = tmp_path / "image/contracts/superplane-bootstrap-management-qualification.json"
    contract.parent.mkdir()
    shutil.copyfile(gateway / "contracts/superplane-bootstrap-management-qualification.json", contract)
    spec = importlib.util.spec_from_file_location("isolated_management_boundary", target)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    image = "qualified@sha256:845ce1dc5c4d3a1379c548e48d8fd269b1977118793738fc02a6883413fd6117"
    source = module.qualified_source(image)
    assert source["revision"] == "0025522e4a21c5373aa24aa3f0473ccbef4d5f66"
    assert source["management_components_revoked"] is True
    assert "acquisition_prefix" not in source
    contract.write_text(contract.read_text() + " ")
    with pytest.raises(ValueError, match="qualification changed"):
        module.qualified_source(image)


def test_complete_reader_successor_is_exact_and_preserves_recovery_scope(tmp_path):
    gateway = Path(__file__).resolve().parents[2]
    subprocess.run([str(gateway / "scripts/stage-contracts.sh")], check=True, capture_output=True)
    target = tmp_path / "image/src/shared/domain_bootstrap_boundary.py"
    target.parent.mkdir(parents=True)
    shutil.copyfile(gateway / "src/shared/domain_bootstrap_boundary.py", target)
    contract = tmp_path / "image/contracts/superplane-bootstrap-complete-reader-qualification.json"
    contract.parent.mkdir()
    shutil.copyfile(gateway / "contracts/superplane-bootstrap-complete-reader-qualification.json", contract)
    spec = importlib.util.spec_from_file_location("isolated_complete_reader_boundary", target)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    image = "qualified@sha256:2be8cda98aee7b5384897c5cca706c422f145c190e0c71f7b31ee144c68c60a7"
    source = module.qualified_source(image)
    assert source["revision"] == "35a86b614e2e7e5128cc9332094454cfaecc363b"
    assert source["reader_management_components_recovery"] is True
    assert len(source["hashes"]) == 156
    assert "workspace_bootstrap/superplane_bootstrap/_provider_metadata/eks.py" in source["hashes"]
    for flag in ("partial_reader_components_recovery", "first_reader_components_recovery", "acquisition_prefix"):
        assert flag not in source
    assert module.qualified_source("qualified@sha256:" + "a" * 64) is None
    contract.write_text(contract.read_text() + " ")
    with pytest.raises(ValueError, match="qualification changed"):
        module.qualified_source(image)


def test_first_reader_qualification_is_exact_and_does_not_allow_partial_components(tmp_path):
    gateway = Path(__file__).resolve().parents[2]
    subprocess.run([str(gateway / "scripts/stage-contracts.sh")], check=True, capture_output=True)
    target = tmp_path / "image/src/shared/domain_bootstrap_boundary.py"
    target.parent.mkdir(parents=True)
    shutil.copyfile(gateway / "src/shared/domain_bootstrap_boundary.py", target)
    contract = tmp_path / "image/contracts/superplane-bootstrap-first-reader-qualification.json"
    contract.parent.mkdir()
    shutil.copyfile(gateway / "contracts/superplane-bootstrap-first-reader-qualification.json", contract)
    spec = importlib.util.spec_from_file_location("isolated_first_reader_boundary", target)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    image = "qualified@sha256:91ab77776b8604a946e26b2ca541d3106538dbe83a1991b9839e0d17a1603598"
    source = module.qualified_source(image)
    assert source["revision"] == "b00619e236dbf7008ddf30b48b40e6be94163e0f"
    assert source["first_reader_components_recovery"] is True
    assert source["reader_management_components_recovery"] is True
    assert len(source["hashes"]) == 153
    assert "partial_reader_components_recovery" not in source
    assert "acquisition_prefix" not in source
    contract.write_text(contract.read_text() + " ")
    with pytest.raises(ValueError, match="qualification changed"):
        module.qualified_source(image)
