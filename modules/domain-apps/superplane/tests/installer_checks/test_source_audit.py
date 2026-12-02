import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock
from types import SimpleNamespace

import pytest

from installation import source_audit as audit


def event(timestamp, *, namespace="selected", stream="kube-apiserver-audit-a"):
    return {
        "timestamp": timestamp,
        "eventId": str(timestamp),
        "logStreamName": stream,
        "message": json.dumps({"objectRef": {"namespace": namespace}}),
    }


def collect(pages, *, end=2 * audit.DAY_MS):
    client = SimpleNamespace(get_paginator=lambda name: SimpleNamespace(paginate=pages))
    return audit.read(
        client,
        group="selected-group",
        namespace="selected",
        pattern='"pod"',
        start=0,
        end=end,
    )


def test_complete_pagination_inclusive_boundaries_and_original_filters():
    rows = [event(t) for t in (0, audit.DAY_MS - 1, audit.DAY_MS, 2 * audit.DAY_MS)]
    queries = []

    def pages(**query):
        queries.append(query)
        selected = [
            r for r in rows if query["startTime"] <= r["timestamp"] <= query["endTime"]
        ]
        # An empty page is not evidence that pagination has finished.
        yield {"events": []}
        for row in selected:
            yield {"events": [row]}

    assert [r for r, _ in collect(pages)] == rows
    queries.sort(key=lambda q: q["startTime"])
    assert [(q["startTime"], q["endTime"]) for q in queries] == [
        (0, audit.DAY_MS - 1),
        (audit.DAY_MS, 2 * audit.DAY_MS - 1),
        (2 * audit.DAY_MS, 2 * audit.DAY_MS),
    ]
    assert all(
        q["logGroupName"] == "selected-group"
        and q["filterPattern"] == '"pod"'
        and q["logStreamNamePrefix"] == "kube-apiserver-audit-"
        for q in queries
    )


def test_only_original_namespace_streams_count_and_duplicates_are_preserved():
    original = event(1)
    rows = [event(2, namespace="foreign"), event(3, stream="other"), original, original]
    assert [r for r, _ in collect(lambda **_: [{"events": rows}], end=10)] == [
        original,
        original,
    ]


def test_global_event_limit_across_windows(monkeypatch):
    monkeypatch.setattr(audit, "MAX_EVENTS", 3)
    with pytest.raises(ValueError):
        collect(lambda **q: [{"events": [event(q["startTime"])] * 2}])


def test_four_parallel_windows_preserve_complete_history():
    barrier, lock = Barrier(4), Lock()
    active = peak = 0

    def pages(**q):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        barrier.wait(timeout=10)
        try:
            yield {"events": [event(q["startTime"])]}
        finally:
            with lock:
                active -= 1

    result = collect(pages, end=8 * audit.DAY_MS - 1)
    assert [r["timestamp"] for r, _ in result] == [n * audit.DAY_MS for n in range(8)]
    assert peak == 4 and active == 0


def test_failed_late_window_cannot_return_partial_history_and_reads_join():
    started, failed, release, ended = Event(), Event(), Event(), Event()

    def pages(**q):
        if q["startTime"] == 0:
            started.set()
            assert release.wait(timeout=10)
            ended.set()
            return [{"events": [event(0)]}]
        assert started.wait(timeout=10)
        failed.set()
        raise PermissionError("audit history unavailable")

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(collect, pages, end=audit.DAY_MS)
        assert started.wait(timeout=10)
        assert failed.wait(timeout=10)
        assert not future.done()
        release.set()
        with pytest.raises(PermissionError, match="audit history unavailable"):
            future.result(timeout=10)
    assert ended.is_set()


@pytest.mark.parametrize("end", [-1, True, 32 * audit.DAY_MS])
def test_unbounded_or_invalid_range_refuses_before_aws(end):
    def unexpected(**_):
        raise AssertionError("AWS called for invalid range")

    with pytest.raises(ValueError):
        collect(unexpected, end=end)
