"""Reject unknown source/SDK before a Spot backport changes installed files."""

import hashlib
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "spot_installer", ROOT / "images/skypilot/install_nebius_spot.py"
)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


@pytest.mark.parametrize("sky,sdk", [("0.14.3", "0.6.12"), ("0.12.3", "0.3.70")])
def test_incompatible_versions_do_not_touch_provider(tmp_path, sky, sdk):
    with pytest.raises(RuntimeError, match="requires SkyPilot"):
        installer.install(tmp_path, sky, sdk)
    assert not list(tmp_path.iterdir())


def test_unknown_provider_is_not_patched(tmp_path):
    path = tmp_path / "provision/nebius/utils.py"
    path.parent.mkdir(parents=True)
    original = b"# unexpected provider implementation\n"
    path.write_bytes(original)
    with pytest.raises(RuntimeError, match="Unknown Nebius provider"):
        installer.install(tmp_path, "0.12.3", "0.6.12")
    assert path.read_bytes() == original


def test_unexpected_launch_shape_does_not_touch_provider(tmp_path, monkeypatch):
    path = tmp_path / "provision/nebius/utils.py"
    path.parent.mkdir(parents=True)
    original = b"def launch():\n    pass\n"
    path.write_bytes(original)
    monkeypatch.setattr(
        installer, "SOURCE_SHA256", hashlib.sha256(original).hexdigest()
    )
    with pytest.raises(RuntimeError, match="Unknown Nebius launch shape"):
        installer.install(tmp_path, "0.12.3", "0.6.12")
    assert path.read_bytes() == original
