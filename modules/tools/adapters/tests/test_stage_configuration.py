"""The protected stage binds the published image to reviewed generations."""

import importlib.util
import json
import stat
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "stage_configuration.py"
spec = importlib.util.spec_from_file_location("stage_configuration", SCRIPT)
stage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage)


def release():
    return {"schema_version": "1.0", "source_revision": "a" * 40, "image_digest": "sha256:" + "b" * 64}


def test_stage_configuration_retains_published_digest_and_reviewed_generations():
    result = stage.configuration(release(), source="a" * 40, group_generation="2", backend_generation="3")
    assert result.mode == "foundation"
    assert result.release.image_digest == release()["image_digest"]
    assert result.release.group == "atlassian-foundation"
    assert (result.release.group_generation, result.release.backend_generation) == (2, 3)


@pytest.mark.parametrize(
    "change",
    ["source", "digest", "schema", "group_generation", "backend_generation"],
)
def test_stage_configuration_refuses_unbound_image_or_generations(change):
    publication = release()
    source, group, backend = "a" * 40, "2", "3"
    if change == "source":
        source = "c" * 40
    elif change == "digest":
        publication["image_digest"] = "latest"
    elif change == "schema":
        publication["schema_version"] = "unknown"
    elif change == "group_generation":
        group = "0"
    else:
        backend = "bad"
    with pytest.raises(ValueError):
        stage.configuration(publication, source=source, group_generation=group, backend_generation=backend)


def test_stage_configuration_main_writes_private_config_once(tmp_path, monkeypatch):
    publication = tmp_path / "publication.json"
    publication.write_text(json.dumps(release()))
    output = tmp_path / "configuration.json"
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    monkeypatch.setenv("ADP_SOURCE_REVISION", "a" * 40)
    monkeypatch.setenv("ADP_TOOLS_ADAPTER_GROUP_GENERATION", "2")
    monkeypatch.setenv("ADP_TOOLS_ADAPTER_BACKEND_GENERATION", "3")
    monkeypatch.setattr(
        sys, "argv", ["stage_configuration.py", "--publication", str(publication), "--output", str(output)]
    )
    stage.main()
    assert json.loads(output.read_text())["release"]["image_digest"] == release()["image_digest"]
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        stage.main()
