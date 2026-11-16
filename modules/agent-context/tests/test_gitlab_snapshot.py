import base64
import hashlib
import importlib.util
import io
import stat
import zipfile
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "gitlab_snapshot", Path(__file__).parents[1] / "images/ingestion/gitlab_snapshot.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def payload(paths):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for path, mode in paths:
            entry = zipfile.ZipInfo(path)
            entry.external_attr = mode << 16
            archive.writestr(entry, "source content")
    raw = data.getvalue()
    return {
        "archive": base64.b64encode(raw).decode(),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "source_revision": "a" * 40,
    }


def test_exact_snapshot(tmp_path):
    result = payload([("repo-sha/docs/readme.md", stat.S_IFREG)])
    assert module.extract_snapshot(result, tmp_path, "a" * 40) == "a" * 40
    assert (tmp_path / "docs/readme.md").read_text() == "source content"


@pytest.mark.parametrize(
    "path,mode",
    [
        ("repo/../escape", stat.S_IFREG),
        ("/absolute/file", stat.S_IFREG),
        ("repo/link", stat.S_IFLNK),
        ("repo/.git/config", stat.S_IFREG),
        ("repo/a\\b", stat.S_IFREG),
    ],
)
def test_untrusted_archive_paths(tmp_path, path, mode):
    with pytest.raises(ValueError):
        module.extract_snapshot(payload([(path, mode)]), tmp_path, "a" * 40)


@pytest.mark.parametrize("change", ["revision", "digest", "duplicate", "mixed-root", "size"])
def test_archive_integrity(tmp_path, monkeypatch, change):
    paths = [("repo/a", stat.S_IFREG)]
    if change == "duplicate":
        paths.append(paths[0])
    if change == "mixed-root":
        paths.append(("other/b", stat.S_IFREG))
    result = payload(paths)
    if change == "revision":
        result["source_revision"] = "b" * 40
    if change == "digest":
        result["sha256"] = "0" * 64
    if change == "size":
        monkeypatch.setattr(module, "MAX_EXPANDED", 1)
    with pytest.raises(ValueError):
        module.extract_snapshot(result, tmp_path, "a" * 40)
