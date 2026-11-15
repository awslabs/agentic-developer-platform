"""Historical source proof verifies compressed image bytes and overlay semantics."""

import hashlib
import io
import json
import tarfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.agentauth import task_board_read_evidence as module
from src.agentauth.task_board_read_evidence import HistoricalBoardReadEvidence, _events, image_sources

ACCOUNT = "123456789012"
REGION = "us-east-1"
PATH = "app/lib/tool.py"
CONTENT = b"def read():\n    return {'read_only': True}\n"


def layer(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for path, content, kind in entries:
            info = tarfile.TarInfo(path)
            info.type = kind
            info.size = len(content) if kind == tarfile.REGTYPE else 0
            archive.addfile(info, io.BytesIO(content) if kind == tarfile.REGTYPE else None)
    return output.getvalue()


def setup(monkeypatch, layers):
    blobs = {"sha256:" + hashlib.sha256(blob).hexdigest(): blob for blob in layers}
    descriptors = [{"digest": "sha256:" + hashlib.sha256(blob).hexdigest(), "size": len(blob)} for blob in layers]
    manifest = json.dumps({"schemaVersion": 2, "layers": descriptors}, separators=(",", ":"))
    digest = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
    image = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/fixture@{digest}"
    ecr = SimpleNamespace(
        batch_get_image=Mock(return_value={"images": [{"imageManifest": manifest, "imageId": {"imageDigest": digest}}]}),
        get_download_url_for_layer=Mock(side_effect=lambda **kwargs: {"downloadUrl": "https://bucket.s3.amazonaws.com/" + kwargs["layerDigest"]}),
    )

    class Download:
        def __init__(self, blob):
            self.blob = blob

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            yield self.blob

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kwargs):
            assert kwargs["allow_redirects"] is False and self.trust_env is False
            return Download(blobs[url.rsplit("/", 1)[1]])

    monkeypatch.setattr("src.agentauth.task_board_read_evidence.requests.Session", Session)
    return ecr, image, blobs, descriptors


def verify(ecr, image):
    return image_sources(ecr, image=image, account=ACCOUNT, region=REGION, expected={PATH: hashlib.sha256(CONTENT).hexdigest()})


def test_original_image_sources_verified_without_fetching_unrelated_base(monkeypatch):
    ecr, image, _, descriptors = setup(monkeypatch, [layer([("base.txt", b"base", tarfile.REGTYPE)]), layer([(PATH, CONTENT, tarfile.REGTYPE)])])
    result = verify(ecr, image)
    assert result["sources"] == {PATH: hashlib.sha256(CONTENT).hexdigest()}
    assert result["layers"] == [descriptors[-1]["digest"]]
    assert ecr.get_download_url_for_layer.call_count == 1


@pytest.mark.parametrize(
    "entry",
    [
        (PATH, b"", tarfile.SYMTYPE),
        ("app/lib/.wh.tool.py", b"", tarfile.REGTYPE),
        ("app/lib/.wh..wh..opq", b"", tarfile.REGTYPE),
        ("app/lib", b"", tarfile.SYMTYPE),
        (PATH, b"changed source", tarfile.REGTYPE),
    ],
)
def test_shadowed_removed_or_changed_source_never_uses_older_layer(monkeypatch, entry):
    ecr, image, _, _ = setup(monkeypatch, [layer([(PATH, CONTENT, tarfile.REGTYPE)]), layer([entry])])
    with pytest.raises(ValueError):
        verify(ecr, image)


def test_compressed_layer_digest_is_verified_before_trusting_members(monkeypatch):
    ecr, image, blobs, descriptors = setup(monkeypatch, [layer([(PATH, CONTENT, tarfile.REGTYPE)])])
    blobs[descriptors[0]["digest"]] = blobs[descriptors[0]["digest"]][:-1] + b"X"
    with pytest.raises(ValueError, match="layer digest"):
        verify(ecr, image)


@pytest.mark.parametrize("marker", ["app/lib/.wh..wh..opq", "app/lib/.wh.tool.py"])
@pytest.mark.parametrize("reverse", [False, True])
def test_same_layer_source_survives_whiteout_of_lower_layers(monkeypatch, marker, reverse):
    entries = [(marker, b"", tarfile.REGTYPE), (PATH, CONTENT, tarfile.REGTYPE)]
    if reverse:
        entries.reverse()
    ecr, image, _, descriptors = setup(monkeypatch, [layer([(PATH, b"obsolete", tarfile.REGTYPE)]), layer(entries)])
    assert verify(ecr, image)["layers"] == [descriptors[-1]["digest"]]


def test_image_manifest_hash_and_account_cannot_be_substituted(monkeypatch):
    ecr, image, _, _ = setup(monkeypatch, [layer([(PATH, CONTENT, tarfile.REGTYPE)])])
    with pytest.raises(ValueError, match="selected account"):
        verify(ecr, image.replace(ACCOUNT, "222222222222"))
    ecr.batch_get_image.return_value["images"][0]["imageManifest"] += " "
    with pytest.raises(ValueError, match="manifest digest"):
        verify(ecr, image)


def test_worker_namespace_must_match_exact_native_grant_before_any_aws_read():
    aws = SimpleNamespace(client=Mock(side_effect=AssertionError("No AWS request permitted")))
    evidence = HistoricalBoardReadEvidence(
        aws=aws,
        account=ACCOUNT,
        region=REGION,
        log_group="fixture",
        gateway_request_id="10000000-0000-4000-8000-000000000001",
        worker_namespace="other-workers",
        gateway_namespace="gateway",
    )
    with pytest.raises(ValueError, match="namespace differs"):
        evidence._read({"workload": {"namespace": "workers"}})


@pytest.mark.parametrize("tokens", [["same", "same"], ["first", "second", "first"]])
def test_repeated_or_cyclic_event_token_is_incomplete_not_success(tokens):
    logs = SimpleNamespace(filter_log_events=Mock(side_effect=[{"events": [], "nextToken": token} for token in tokens]))
    with pytest.raises(ValueError, match="did not progress"):
        _events(logs, "fixture", start=1, end=2, needle="fixture")


def log_event(identifier, message="fixture"):
    return {"eventId": identifier, "message": message, "logStreamName": "stream", "timestamp": 1, "ingestionTime": 2}


def test_complete_large_request_inventory_uses_native_pages_without_more_calls():
    # A noisy but exact request exceeds the former 40 * 100 event ceiling.
    # Model the API honoring a requested limit while also returning fewer than
    # that limit because of its independent page-byte boundary.
    expected = [log_event(f"{i:05d}") for i in range(4274)]

    def page(**kwargs):
        assert {key: value for key, value in kwargs.items() if key not in {"limit", "nextToken"}} == {
            "logGroupName": "fixture",
            "startTime": 1,
            "endTime": 2,
            "filterPattern": '"request"',
        }
        offset = int(kwargs.get("nextToken", "0"))
        rows = expected[offset : offset + min(kwargs["limit"], 850)]
        return {"events": rows, **({"nextToken": str(offset + len(rows))} if rows else {})}

    logs = SimpleNamespace(filter_log_events=Mock(side_effect=page))
    assert _events(logs, "fixture", start=1, end=2, needle="request") == expected
    assert logs.filter_log_events.call_count == 7


def test_empty_and_partial_pages_continue_until_token_is_absent_and_deduplicate():
    first, last = log_event("1"), log_event("2")
    pages = [
        {"events": [], "nextToken": "first"},
        {"events": [last], "nextToken": "second"},
        {"events": [], "nextToken": "third"},
        {"events": [dict(last), first], "nextToken": "fourth"},
        {"events": []},
    ]
    logs = SimpleNamespace(filter_log_events=Mock(side_effect=pages))
    assert _events(logs, "fixture", start=1, end=2, needle="fixture") == [first, last]
    assert [call.kwargs.get("nextToken") for call in logs.filter_log_events.call_args_list] == [None, "first", "second", "third", "fourth"]


@pytest.mark.parametrize("complete", [False, True])
def test_call_bound_never_returns_a_partial_inventory(complete):
    pages = [{"events": [log_event(str(index))], "nextToken": str(index)} for index in range(40)]
    if complete:
        pages[-1].pop("nextToken")
    logs = SimpleNamespace(filter_log_events=Mock(side_effect=pages))
    if complete:
        assert len(_events(logs, "fixture", start=1, end=2, needle="fixture")) == 40
    else:
        with pytest.raises(ValueError, match="inventory is incomplete"):
            _events(logs, "fixture", start=1, end=2, needle="fixture")
    assert logs.filter_log_events.call_count == 40


@pytest.mark.parametrize("field", ["message", "logStreamName", "timestamp", "ingestionTime"])
def test_duplicate_event_id_cannot_replace_different_historical_contents(field):
    original = log_event("1")
    replacement = {**original, field: "different"}
    logs = SimpleNamespace(filter_log_events=Mock(side_effect=[{"events": [original], "nextToken": "second"}, {"events": [replacement]}]))
    with pytest.raises(ValueError, match="duplicate event contents differ"):
        _events(logs, "fixture", start=1, end=2, needle="fixture")


@pytest.mark.parametrize("overflow", [False, True])
def test_retained_event_count_bound_is_independent_of_native_page_size(overflow):
    first_page = [log_event(str(index)) for index in range(10000)]
    second_page = [log_event("10000")] if overflow else [dict(first_page[-1])]
    logs = SimpleNamespace(filter_log_events=Mock(side_effect=[{"events": first_page, "nextToken": "second"}, {"events": second_page}]))
    if overflow:
        with pytest.raises(ValueError, match="event count exceeds bound"):
            _events(logs, "fixture", start=1, end=2, needle="fixture")
    else:
        assert len(_events(logs, "fixture", start=1, end=2, needle="fixture")) == 10000


@pytest.mark.parametrize("overflow", [False, True])
def test_retained_bytes_are_bounded_in_utf8_without_charging_identical_duplicates(monkeypatch, overflow):
    event = log_event("1", "Unicode: \N{GREEK SMALL LETTER PI}")
    encoded_bytes = len(json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode())
    monkeypatch.setattr(module, "_MAX_EVENT_BYTES", encoded_bytes - int(overflow))
    logs = SimpleNamespace(filter_log_events=Mock(side_effect=[{"events": [event], "nextToken": "second"}, {"events": [dict(event)]}]))
    if overflow:
        with pytest.raises(ValueError, match="event bytes exceed bound"):
            _events(logs, "fixture", start=1, end=2, needle="fixture")
    else:
        assert _events(logs, "fixture", start=1, end=2, needle="fixture") == [event]
