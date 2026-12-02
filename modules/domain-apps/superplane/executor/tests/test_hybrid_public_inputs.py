"""The offline hybrid installer accepts pinned bytes and the upstream source layout."""

import hashlib
import importlib.util
import io
import tarfile
from pathlib import Path

import pytest


@pytest.fixture
def fetcher():
    path = (
        Path(__file__).resolve().parents[2]
        / "images/native-node/fetch_hybrid_public_inputs.py"
    )
    spec = importlib.util.spec_from_file_location("hybrid_public_inputs", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upstream_codeload_source_exposes_signing_key(fetcher, tmp_path):
    commit = "a" * 40
    content = b"// Key\n-----BEGIN PGP PUBLIC KEY BLOCK-----\nfixture\n-----END PGP PUBLIC KEY BLOCK-----\n"
    source = tmp_path / "source.tar.gz"
    with tarfile.open(source, "w:gz") as archive:
        info = tarfile.TarInfo(f"aws-eks-hybrid-{commit[:7]}/internal/ssm/source.go")
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))
    assert fetcher.signing_key(source, commit) == content.split(b"// Key\n")[1]


@pytest.mark.parametrize("content", [b"valid", b"wrong", b"oversize"])
def test_pinned_download_removes_invalid_partial_bytes(
    fetcher, monkeypatch, tmp_path, content
):
    monkeypatch.setattr(fetcher, "urlopen", lambda *args, **kwargs: io.BytesIO(content))
    destination = tmp_path / "input"
    expected = hashlib.sha256(b"valid").hexdigest()
    if content == b"valid":
        fetcher.retrieve("https://example.test/input", expected, destination, 7)
        assert destination.read_bytes() == content
    else:
        with pytest.raises(ValueError):
            fetcher.retrieve("https://example.test/input", expected, destination, 7)
        assert not destination.exists()
