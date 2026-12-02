"""Denied unrelated procfs entries cannot prevent owned process cleanup."""

from pathlib import Path
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import psutil
from psutil import _pslinux
import pytest

from installation import skypilot_runtime as runtime


@pytest.fixture
def tree(monkeypatch, tmp_path):
    processes = {}

    def add(pid, ppid, created=100, threads=None):
        process = Mock(pid=pid)
        process.ppid.return_value = ppid
        process.create_time.return_value = created
        processes[pid] = process
        for tid, children in (threads or {pid: []}).items():
            task = tmp_path / str(pid) / "task" / str(tid)
            task.mkdir(parents=True)
            (task / "children").write_text(" ".join(map(str, children)))
        return process

    root = add(10, 1, threads={10: [11], 12: [13, 11]})
    add(11, 10, threads={11: [14]})
    add(13, 10)
    add(14, 11)
    monkeypatch.setattr(_pslinux, "get_procfs_path", lambda: str(tmp_path))
    monkeypatch.setattr(psutil, "Process", lambda pid: processes[pid])
    return root, processes, tmp_path, add


def test_all_parent_threads_and_recursive_descendants_are_included(tree):
    root, _, _, _ = tree
    assert [p.pid for p in runtime.linux_process_children(root)] == [11, 13]
    assert [p.pid for p in runtime.linux_process_children(root, True)] == [11, 13, 14]


@pytest.mark.parametrize("field", ["ppid", "create_time"])
def test_reparented_or_reused_child_is_excluded(tree, field):
    root, processes, _, _ = tree
    getattr(processes[11], field).return_value = 2 if field == "ppid" else 99
    assert [p.pid for p in runtime.linux_process_children(root, True)] == [13]


def test_vanished_child_is_skipped(tree):
    root, processes, _, _ = tree
    processes[11].ppid.side_effect = psutil.NoSuchProcess(11)
    assert [p.pid for p in runtime.linux_process_children(root, True)] == [13]


def test_vanished_thread_is_skipped(tree):
    root, _, path, _ = tree
    (path / "10/task/12/children").unlink()
    assert [p.pid for p in runtime.linux_process_children(root, True)] == [11, 14]


@pytest.mark.parametrize("denied_pid", [10, 11])
def test_actual_parent_or_descendant_procfs_denial_propagates(
    tree, monkeypatch, denied_pid
):
    root, _, _, _ = tree
    original = Path.read_text

    def read(path, *args, **kwargs):
        if path.parts[-4] == str(denied_pid):
            raise PermissionError("owned process cannot be inspected")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    with pytest.raises(PermissionError):
        runtime.linux_process_children(root, True)


def test_actual_descendant_identity_denial_propagates(tree):
    root, processes, _, _ = tree
    processes[11].ppid.side_effect = psutil.AccessDenied(11)
    with pytest.raises(psutil.AccessDenied):
        runtime.linux_process_children(root, True)


def test_root_pid_reuse_is_not_hidden(tree):
    root, _, _, _ = tree
    root._raise_if_pid_reused.side_effect = psutil.NoSuchProcess(10)
    with pytest.raises(psutil.NoSuchProcess):
        runtime.linux_process_children(root, True)


def test_cycle_cannot_revisit_root_or_duplicate_descendants(tree):
    root, _, path, _ = tree
    (path / "14/task/14/children").write_text("10 11")
    assert [p.pid for p in runtime.linux_process_children(root, True)] == [11, 13, 14]


@pytest.mark.parametrize("error", [PermissionError(), psutil.AccessDenied(42)])
def test_global_denial_uses_scoped_fallback_and_install_is_idempotent(
    monkeypatch, error
):
    original = Mock(side_effect=error)
    fallback = Mock(return_value=["owned child"])
    monkeypatch.setattr(psutil.Process, "children", original)
    monkeypatch.setattr(runtime, "linux_process_children", fallback)
    original._superplane_children_fallback = False
    runtime.install_process_children_fallback()
    installed = psutil.Process.children
    runtime.install_process_children_fallback()
    assert psutil.Process.children is installed
    parent = psutil.Process()
    assert parent.children(recursive=True) == ["owned child"]
    fallback.assert_called_once_with(parent, recursive=True)


def test_success_keeps_original_psutil_result(monkeypatch):
    original = Mock(return_value=["normal child"])
    original._superplane_children_fallback = False
    monkeypatch.setattr(psutil.Process, "children", original)
    fallback = Mock()
    monkeypatch.setattr(runtime, "linux_process_children", fallback)
    runtime.install_process_children_fallback()
    assert psutil.Process().children() == ["normal child"]
    fallback.assert_not_called()


def test_unexpected_global_error_is_not_hidden(monkeypatch):
    original = Mock(side_effect=ValueError("corrupt procfs"))
    original._superplane_children_fallback = False
    monkeypatch.setattr(psutil.Process, "children", original)
    runtime.install_process_children_fallback()
    with pytest.raises(ValueError):
        psutil.Process().children()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs contract")
def test_real_thread_spawned_child_is_found_and_cleaned_after_global_denial(
    monkeypatch,
):
    # Keep the creating thread alive until after enumeration: its task children
    # entry, rather than the main thread's entry, owns the subprocess.
    with ThreadPoolExecutor(max_workers=1) as executor:
        child = executor.submit(
            subprocess.Popen, [sys.executable, "-c", "import time; time.sleep(30)"]
        ).result()
        try:
            original = Mock(side_effect=PermissionError("unrelated process"))
            original._superplane_children_fallback = False
            monkeypatch.setattr(psutil.Process, "children", original)
            runtime.install_process_children_fallback()
            own_children = psutil.Process().children(recursive=True)
            found = [process for process in own_children if process.pid == child.pid]
            assert len(found) == 1
            assert found[0].ppid() == psutil.Process().pid
            found[0].terminate()
            assert child.wait(timeout=5) < 0
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
