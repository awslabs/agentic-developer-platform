"""Reject an unqualified SkyPilot build before installing the native cleanup hook."""

import importlib.util
from pathlib import Path

import pytest

IMAGE = Path(__file__).resolve().parents[1] / "images/skypilot"
spec = importlib.util.spec_from_file_location(
    "aws_cleanup_installer", IMAGE / "install_aws_fallback_cleanup.py"
)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def test_unknown_version_does_not_read_or_write_package(tmp_path):
    with pytest.raises(RuntimeError, match="0.12.3"):
        installer.install(tmp_path, "0.14.3")
    assert list(tmp_path.iterdir()) == []


def test_changed_provider_source_is_not_patched(tmp_path):
    source = tmp_path / "provision/aws/instance.py"
    source.parent.mkdir(parents=True)
    source.write_text("# unknown provider version\n")
    with pytest.raises(RuntimeError, match="Unrecognized AWS termination source"):
        installer.install(tmp_path, "0.12.3")
    assert source.read_text() == "# unknown provider version\n"
    assert not source.with_name("adp_fallback_cleanup.py").exists()
