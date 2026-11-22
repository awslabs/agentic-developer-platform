"""Transient procfs access races retry the whole process tree; persistent errors remain."""

from unittest.mock import Mock

import psutil
from psutil import _pslinux
import pytest

from installation import skypilot_runtime


@pytest.mark.parametrize(
    "error", [PermissionError("/proc/42/stat"), psutil.AccessDenied(42)]
)
def test_scan_retries_transient_exec_race_without_skipping_any_process(
    monkeypatch, error
):
    result = {42: 1, 43: 42}
    original = Mock(side_effect=[error, error, error, result])
    original._superplane_scan_retry = False
    monkeypatch.setattr(_pslinux, "ppid_map", original)
    sleep = Mock()
    monkeypatch.setattr(skypilot_runtime.time, "sleep", sleep)
    skypilot_runtime.install_process_scan_retry()
    wrapped = _pslinux.ppid_map
    skypilot_runtime.install_process_scan_retry()
    assert _pslinux.ppid_map is wrapped
    assert wrapped() is result
    assert original.call_count == 4 and sleep.call_count == 3
    assert all(call.args == (0.05,) for call in sleep.call_args_list)


def test_persistent_owned_process_denial_still_fails_after_half_second_budget(
    monkeypatch,
):
    error = PermissionError("/proc/42/stat")
    original = Mock(side_effect=error)
    original._superplane_scan_retry = False
    monkeypatch.setattr(_pslinux, "ppid_map", original)
    sleep = Mock()
    monkeypatch.setattr(skypilot_runtime.time, "sleep", sleep)
    skypilot_runtime.install_process_scan_retry()
    with pytest.raises(PermissionError) as raised:
        _pslinux.ppid_map()
    assert raised.value is error
    assert original.call_count == 11 and sleep.call_count == 10


def test_other_scan_errors_are_not_retried(monkeypatch):
    original = Mock(side_effect=ValueError("invalid procfs result"))
    original._superplane_scan_retry = False
    monkeypatch.setattr(_pslinux, "ppid_map", original)
    sleep = Mock()
    monkeypatch.setattr(skypilot_runtime.time, "sleep", sleep)
    skypilot_runtime.install_process_scan_retry()
    with pytest.raises(ValueError):
        _pslinux.ppid_map()
    assert original.call_count == 1
    sleep.assert_not_called()
