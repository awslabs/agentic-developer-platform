"""#9710 AC-01: the vendored dataset reports its own count, commit and license, and fails closed without one."""

import pytest

from eval_datasets import exercism_python


def test_manifest_reports_license_commit_and_exercise_count():
    data = exercism_python.manifest()
    assert data["license"] == "MIT"
    assert len(data["commit"]) == 40
    assert len(data["exercises"]) >= 20


def test_load_tasks_reads_real_instructions_stub_and_hidden_tests():
    tasks = exercism_python.load_tasks(limit=1)
    assert len(tasks) == 1
    task = tasks[0]
    assert task.instructions.strip() and task.stub.strip() and task.test_source.strip()
    assert task.difficulty in exercism_python.DIFFICULTIES
    assert task.metadata["license"] == "MIT"
    assert task.metadata["commit"] == exercism_python.manifest()["commit"]


def test_difficulty_filter_returns_only_that_label_and_every_label_is_represented():
    for difficulty in exercism_python.DIFFICULTIES:
        tasks = exercism_python.load_tasks(difficulty=difficulty)
        assert tasks, f"no vendored exercises at difficulty={difficulty!r}"
        assert all(task.difficulty == difficulty for task in tasks)


def test_limit_takes_the_first_n_entries_in_manifest_order():
    all_tasks = exercism_python.load_tasks()
    limited = exercism_python.load_tasks(limit=3)
    assert [task.task_id for task in limited] == [
        task.task_id for task in all_tasks[:3]
    ]


def test_missing_license_file_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(exercism_python, "LICENSE_FILE", tmp_path / "missing-license")
    with pytest.raises(RuntimeError):
        exercism_python.manifest()


def test_task_ids_are_unique():
    tasks = exercism_python.load_tasks()
    ids = [task.task_id for task in tasks]
    assert len(ids) == len(set(ids))


def test_task_ids_selects_exactly_those_slugs_in_the_given_order_and_ignores_other_filters():
    tasks = exercism_python.load_tasks(
        task_ids=["say", "leap"], difficulty="easy", limit=1
    )
    assert [task.task_id for task in tasks] == ["say", "leap"]
    assert (
        tasks[0].difficulty == "hard"
    )  # "say" is hard; the explicit id list overrides --difficulty


def test_task_ids_rejects_an_unknown_slug():
    with pytest.raises(ValueError, match="no-such-exercise"):
        exercism_python.load_tasks(task_ids=["leap", "no-such-exercise"])
