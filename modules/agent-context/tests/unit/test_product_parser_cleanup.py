"""Keep native cleanup bounded without mistaking slow deletion for completion."""

import pytest

from product_parser_backend import ProductParserBackend


@pytest.mark.parametrize("deleted_at", [0, 42, None])
def test_cleanup_waits_for_confirmed_deletion(monkeypatch, deleted_at):
    clock = [0]
    calls = []
    monkeypatch.setattr("product_parser_backend.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "product_parser_backend.time.sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    )

    def call(operation, arguments):
        assert operation == "parser.cancel" and arguments == {}
        calls.append(clock[0])
        deleted = deleted_at is not None and clock[0] >= deleted_at
        return {"status": "deleted" if deleted else "deleting"}

    backend = ProductParserBackend(timeout=7200, call=call)
    backend.started = True
    if deleted_at is None:
        with pytest.raises(RuntimeError, match="cleanup is not yet verified"):
            backend.cleanup()
        assert backend.started
        assert clock[0] == 120
    else:
        backend.cleanup()
        assert not backend.started
        assert clock[0] == deleted_at
        count = len(calls)
        backend.cleanup()
        assert len(calls) == count


@pytest.mark.parametrize("status,expected", [(503, "IngestionControlUnavailable"), (403, "RuntimeError"), (409, "RuntimeError")])
def test_only_unavailable_control_responses_are_classified_for_safe_replay(monkeypatch, status, expected):
    from types import SimpleNamespace
    import job_client

    calls = []

    def post(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=status, close=lambda: None)

    monkeypatch.setattr(job_client.requests, "post", post)
    with pytest.raises(RuntimeError) as error:
        job_client.invoke("https://control.example.test", "fixture-grant", "parser.start", {})
    assert type(error.value).__name__ == expected
    assert len(calls) == 1


@pytest.mark.parametrize("operation,unavailable", [("start", True), ("finalize", True), ("stage", False)])
def test_launch_finalize_and_refusals_are_not_replayed(tmp_path, operation, unavailable):
    from types import SimpleNamespace
    import base64
    from job_client import IngestionControlUnavailable

    source = tmp_path / "source"
    source.mkdir()
    (source / "main.py").write_text("value = 1\n")
    identity = dict(asset_id="asset", attempt_id="attempt", invocation_id="attempt", source_digest="a" * 64)
    manifest = SimpleNamespace(**identity, allowed_languages=["python"], resource_limits=SimpleNamespace(deadline_seconds=30))
    calls = []

    def call(name, arguments):
        calls.append(name)
        if name == "parser." + operation:
            error = IngestionControlUnavailable if unavailable else RuntimeError
            raise error("control refused")
        if name == "parser.start":
            return {"manifest": identity}
        if name == "parser.status":
            return {"status": "staging"}
        if name == "parser.stage":
            return {"offset": arguments["offset"] + len(base64.b64decode(arguments["data"]))}
        raise AssertionError(name)

    with pytest.raises(RuntimeError, match="control refused"):
        ProductParserBackend(timeout=30, call=call).run(manifest, str(source), str(tmp_path / "output"))
    assert calls.count("parser." + operation) == 1
