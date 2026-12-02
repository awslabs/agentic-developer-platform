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


def test_compressed_transfer_round_trip_preserves_bytes_and_decompressed_bounds(tmp_path):
    output = tmp_path / 'output'
    output.mkdir()
    source = b'repeated-symbol-identity\n' * 10000
    (output / 'data.scip').write_bytes(source)
    archive_path = tmp_path / 'transfer.tar'
    receipt = export(output, archive_path, len(source))
    assert receipt['bytes'] < len(source) // 10
    assert archive_path.read_bytes().startswith(b'\x1f\x8b')
    decoded = tmp_path / 'decoded'
    decoded.mkdir()
    with archive_path.open('rb') as stream:
        unpack(stream, decoded, flat=True, budget=len(source))
    assert (decoded / 'data.scip').read_bytes() == source
    rejected = tmp_path / 'rejected'
    rejected.mkdir()
    with archive_path.open('rb') as stream, pytest.raises(ValueError, match='byte limit'):
        unpack(stream, rejected, flat=True, budget=len(source) - 1)
    assert not (rejected / 'data.scip').exists()
    second = tmp_path / 'second.tar'
    assert export(output, second, len(source)) == receipt


@pytest.mark.parametrize('lost_replies', [0, 2, 3])
def test_product_backend_transfers_compressed_source_and_result(tmp_path, monkeypatch, lost_replies):
    from types import SimpleNamespace
    from product_parser_backend import ProductParserBackend
    from parser_manifest import compute_tree_digest
    from job_client import IngestionControlUnavailable

    monkeypatch.setattr('product_parser_backend.time.sleep', lambda _: None)

    source, stage, inputs, parsed, result = [tmp_path / name for name in ('source', 'stage', 'inputs', 'parsed', 'result')]
    for directory in (source, stage, inputs, parsed, result):
        directory.mkdir()
    admitted = tmp_path / 'admitted'
    admitted.mkdir()
    (source / 'main.py').write_bytes(b'value = 1\n' * 10000)
    (parsed / 'fixture.scip').write_bytes(b'fixture-result' * 10000)
    manifest = SimpleNamespace(asset_id='asset', attempt_id='attempt', invocation_id='attempt',
                               source_digest=compute_tree_digest(str(source)), allowed_languages=['python'],
                               resource_limits=SimpleNamespace(deadline_seconds=30, output_bytes_max=512 * 1024 * 1024))
    state = {}
    stages = []
    launches = []

    def call(name, arguments):
        if name == 'parser.start':
            launches.append(name)
            state['descriptor'] = {**arguments, 'manifest': {key: getattr(manifest, key) for key in ('asset_id', 'attempt_id', 'invocation_id', 'source_digest')}}
            return {'manifest': state['descriptor']['manifest']}
        if name == 'parser.status':
            return {'status': 'complete' if (stage / 'ready').exists() else 'staging'}
        if name == 'parser.stage':
            import base64
            stages.append(arguments.copy())
            result = receive(stage, arguments['offset'], base64.b64decode(arguments['data']))
            if len(stages) <= lost_replies:
                raise IngestionControlUnavailable('Ingestion operation refused (503)')
            return result
        if name == 'parser.finalize':
            assert (stage / 'source.tar').read_bytes().startswith(b'\x1f\x8b')
            finalize(stage, admitted, inputs, state['descriptor'])
            state['receipt'] = export(parsed, tmp_path / 'result.tar', 512 * 1024 * 1024)
            return {'staged': True}
        if name == 'parser.receipt':
            return state['receipt']
        if name == 'parser.read':
            import base64
            return {'offset': arguments['offset'], 'data': base64.b64encode((tmp_path / 'result.tar').read_bytes()[arguments['offset']:]).decode()}
        raise AssertionError(name)

    backend = ProductParserBackend(timeout=30, call=call)
    if lost_replies == 3:
        with pytest.raises(IngestionControlUnavailable):
            backend.run(manifest, str(source), str(result))
        assert len(stages) == 3
        assert not list(result.iterdir())
        assert not (stage / 'ready').exists()
        return
    assert backend.run(manifest, str(source), str(result)) == 0
    assert launches == ['parser.start']
    assert len(stages) == lost_replies + 1
    assert all(arguments == stages[0] for arguments in stages)
    assert (admitted / 'main.py').read_bytes() == (source / 'main.py').read_bytes()
    assert (result / 'fixture.scip').read_bytes() == (parsed / 'fixture.scip').read_bytes()
