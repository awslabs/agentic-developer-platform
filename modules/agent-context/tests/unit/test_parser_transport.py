import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "images/ingestion"))
from parser_transport import export, finalize, receive, unpack
from parser_manifest import compute_tree_digest


def archive(name="main.py", data=b"print('source')\n", kind=tarfile.REGTYPE):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as target:
        member = tarfile.TarInfo(name)
        member.type = kind
        member.size = len(data) if kind == tarfile.REGTYPE else 0
        target.addfile(member, io.BytesIO(data))
    output.seek(0)
    return output


def test_source_chunks_append_and_replay_exactly(tmp_path):
    assert receive(tmp_path, 0, b"first") == {"offset": 5}
    assert receive(tmp_path, 5, b"second") == {"offset": 11}
    assert receive(tmp_path, 0, b"first") == {"offset": 5}
    assert (tmp_path / "source.tar").read_bytes() == b"firstsecond"
    with pytest.raises(ValueError):
        receive(tmp_path, 0, b"wrong")
    with pytest.raises(ValueError):
        receive(tmp_path, 12, b"gap")


@pytest.mark.parametrize(
    "name,kind",
    [
        ("../escape", tarfile.REGTYPE),
        ("/escape", tarfile.REGTYPE),
        ("a/../../escape", tarfile.REGTYPE),
        ("a//b", tarfile.REGTYPE),
        ("link", tarfile.SYMTYPE),
        ("hardlink", tarfile.LNKTYPE),
        ("device", tarfile.CHRTYPE),
        ("fifo", tarfile.FIFOTYPE),
    ],
)
def test_source_archive_cannot_escape_or_supply_special_files(tmp_path, name, kind):
    with pytest.raises(ValueError):
        unpack(archive(name, kind=kind), tmp_path)


def test_transfer_verifies_archive_and_source_before_releasing_parser(tmp_path):
    stage, source, inputs, expected = [
        tmp_path / name for name in ("stage", "source", "input", "expected")
    ]
    for path in (stage, source, inputs, expected):
        path.mkdir()
    data = b"print('source')\n"
    (expected / "main.py").write_bytes(data)
    payload = archive(data=data).getvalue()
    receive(stage, 0, payload)
    manifest = {"source_digest": compute_tree_digest(str(expected))}
    descriptor = {
        "archive_bytes": len(payload),
        "archive_sha256": hashlib.sha256(payload).hexdigest(),
        "manifest": manifest,
    }
    finalize(stage, source, inputs, descriptor)
    assert (stage / "ready").exists()
    assert (source / "main.py").read_bytes() == data
    assert json.loads((inputs / "input_manifest.json").read_text()) == manifest
    with pytest.raises(ValueError):
        receive(stage, 0, payload)


def test_mismatched_archive_never_releases_parser(tmp_path):
    payload = archive().getvalue()
    receive(tmp_path, 0, payload)
    with pytest.raises(ValueError, match="digest"):
        finalize(
            tmp_path,
            tmp_path / "source",
            tmp_path / "input",
            {"archive_bytes": len(payload), "archive_sha256": "0" * 64},
        )
    assert not (tmp_path / "ready").exists()


def test_output_export_rejects_symlink_and_byte_overflow(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    (output / "link").symlink_to("/etc/passwd")
    with pytest.raises(OSError):
        export(output, tmp_path / "bad.tar", 100)
    (output / "link").unlink()
    (output / "data.scip").write_bytes(b"12345")
    with pytest.raises(ValueError):
        export(output, tmp_path / "large.tar", 4)
    result = export(output, tmp_path / "good.tar", 5)
    assert result["sha256"] == hashlib.sha256((tmp_path / "good.tar").read_bytes()).hexdigest()


def test_output_archive_is_flat_and_bounded(tmp_path):
    with pytest.raises(ValueError):
        unpack(archive("directory/inside"), tmp_path, flat=True)
    with pytest.raises(ValueError):
        unpack(archive(), tmp_path, budget=1)
