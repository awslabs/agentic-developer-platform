"""#9710 AC-02: the scorer must tell a known-correct answer from a known-incorrect one by actually running it.

#9710 R2 (security review): candidate code is untrusted model output. PytestScorer
fails closed unless the caller supplies a real sandbox or explicitly accepts running
without one, and the subprocess environment is always stripped to a minimal set --
see scorer.py's module docstring for the full rationale. Every construction below
passes allow_unsandboxed=True deliberately: this test suite runs real, known-safe
reference solutions and a hand-written broken candidate, never arbitrary model
output, and these are unit tests of the scoring mechanism itself, not of sandboxing.
"""

import os
import subprocess
from unittest.mock import patch

import pytest

from eval_datasets.exercism_python import VENDOR_DIR, load_tasks
from harness import Answer, run_task
from scorer import MINIMAL_ENV, PytestScorer, extract_code


def _leap_task():
    return next(task for task in load_tasks() if task.task_id == "leap")


def _reference_solution(task_id: str) -> str:
    return (VENDOR_DIR / task_id / "reference_solution.py").read_text()


def test_construction_without_a_sandbox_or_explicit_opt_in_fails_closed():
    with pytest.raises(RuntimeError, match="Refusing to execute"):
        PytestScorer()


def test_an_explicitly_empty_sandbox_command_also_fails_closed():
    """A caller-side bug that produces [] instead of None must not silently
    be treated as "sandboxed" -- only `is None` was checked originally."""
    with pytest.raises(RuntimeError, match="Refusing to execute"):
        PytestScorer(sandbox_command=[])


def test_allow_unsandboxed_true_permits_construction_and_real_scoring():
    task = _leap_task()
    code = _reference_solution("leap")
    answer = Answer(
        code=f"```python\n{code}\n```", model_id="test", input_tokens=1, output_tokens=1
    )
    result = PytestScorer(allow_unsandboxed=True).score(task, answer)
    assert result.passed, result.detail


def test_the_real_upstream_solution_passes_attempt_one():
    task = _leap_task()
    code = _reference_solution("leap")
    answer = Answer(
        code=f"```python\n{code}\n```", model_id="test", input_tokens=1, output_tokens=1
    )
    result = PytestScorer(allow_unsandboxed=True).score(task, answer)
    assert result.passed, result.detail


def test_an_incorrect_candidate_fails_with_pytests_own_output_not_a_guess():
    task = _leap_task()
    broken = "def leap_year(year):\n    return True\n"  # wrong for most years
    result = PytestScorer(allow_unsandboxed=True).score(
        task, Answer(code=broken, model_id="test", input_tokens=1, output_tokens=1)
    )
    assert not result.passed
    assert "assert" in result.detail.lower() or "fail" in result.detail.lower()


def test_no_code_returned_fails_without_crashing_and_keeps_the_raw_detail():
    task = _leap_task()
    answer = Answer(
        code="",
        model_id=None,
        input_tokens=0,
        output_tokens=0,
        raw_detail="request timed out",
    )
    result = PytestScorer(allow_unsandboxed=True).score(task, answer)
    assert not result.passed and result.detail == "request timed out"


def test_extract_code_prefers_the_fenced_block_over_surrounding_prose():
    text = "Here is the fix:\n```python\ndef f():\n    return 1\n```\nDone."
    assert extract_code(text).strip() == "def f():\n    return 1"


def test_extract_code_falls_back_to_the_bare_answer_when_there_is_no_fence():
    assert extract_code("def f():\n    return 1").strip() == "def f():\n    return 1"


def test_retry_carries_the_real_first_attempt_failure_into_the_second_prompt():
    task = _leap_task()
    broken = "def leap_year(year):\n    return True\n"
    correct = _reference_solution("leap")
    seen_hints: list[str | None] = []

    class ScriptedArm:
        name = "scripted"

        def answer(self, task, *, retry_hint=None):
            seen_hints.append(retry_hint)
            code = correct if retry_hint else broken
            return Answer(
                code=code, model_id="test-model", input_tokens=5, output_tokens=5
            )

    result = run_task(task, ScriptedArm(), PytestScorer(allow_unsandboxed=True))

    assert result.passed_attempt_1 is False
    assert result.passed_attempt_2 is True
    assert result.passed_final is True
    assert seen_hints[0] is None
    assert seen_hints[1] and (
        "assert" in seen_hints[1].lower() or "fail" in seen_hints[1].lower()
    )
    # Tokens are summed across both real attempts, not just the first.
    assert result.input_tokens == 10 and result.output_tokens == 10


def test_a_first_attempt_pass_takes_no_retry():
    task = _leap_task()
    correct = _reference_solution("leap")
    calls = []

    class AlwaysRightArm:
        name = "right"

        def answer(self, task, *, retry_hint=None):
            calls.append(retry_hint)
            return Answer(
                code=correct, model_id="test-model", input_tokens=4, output_tokens=4
            )

    result = run_task(task, AlwaysRightArm(), PytestScorer(allow_unsandboxed=True))
    assert result.passed_attempt_1 is True
    assert result.passed_attempt_2 is None
    assert len(calls) == 1


def test_the_subprocess_environment_is_always_stripped_to_the_minimal_set(
    monkeypatch,
):
    """A credential this test process happens to export must never reach candidate code."""
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "sentinel-should-never-be-visible")
    task = _leap_task()
    answer = Answer(
        code=_reference_solution("leap"),
        model_id="test",
        input_tokens=1,
        output_tokens=1,
    )

    captured = {}

    def _fake_run(command, **kwargs):
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(command, returncode=0, stdout="", stderr="")

    with patch("scorer.subprocess.run", side_effect=_fake_run):
        PytestScorer(allow_unsandboxed=True).score(task, answer)

    assert captured["env"] == MINIMAL_ENV
    assert "AWS_SECRET_ACCESS_KEY" not in captured["env"]
    assert "AWS_SECRET_ACCESS_KEY" in os.environ  # the real process env is untouched


def test_a_sandbox_command_is_prefixed_with_workdir_substituted():
    task = _leap_task()
    answer = Answer(
        code=_reference_solution("leap"),
        model_id="test",
        input_tokens=1,
        output_tokens=1,
    )

    captured = {}

    def _fake_run(command, **kwargs):
        captured["command"] = command
        captured["cwd"] = kwargs.get("cwd")
        return subprocess.CompletedProcess(command, returncode=0, stdout="", stderr="")

    scorer = PytestScorer(
        sandbox_command=["bwrap", "--ro-bind", "{workdir}", "{workdir}", "--"]
    )
    with patch("scorer.subprocess.run", side_effect=_fake_run):
        scorer.score(task, answer)

    command = captured["command"]
    workdir = str(captured["cwd"])
    assert command[:4] == ["bwrap", "--ro-bind", workdir, workdir]
    assert command[4] == "--"
    # Everything after the sandbox prefix is still the real python -m pytest invocation.
    assert command[5] == __import__("sys").executable
    assert command[6:9] == ["-m", "pytest", "-q"]


def test_no_sandbox_command_means_no_prefix_is_added():
    task = _leap_task()
    answer = Answer(
        code=_reference_solution("leap"),
        model_id="test",
        input_tokens=1,
        output_tokens=1,
    )

    captured = {}

    def _fake_run(command, **kwargs):
        captured["command"] = command
        return subprocess.CompletedProcess(command, returncode=0, stdout="", stderr="")

    with patch("scorer.subprocess.run", side_effect=_fake_run):
        PytestScorer(allow_unsandboxed=True).score(task, answer)

    command = captured["command"]
    assert command[0] == __import__("sys").executable
    assert command[1:4] == ["-m", "pytest", "-q"]
