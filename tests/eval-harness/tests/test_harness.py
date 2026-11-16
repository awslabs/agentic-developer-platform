"""#9710: cost is read once per arm for exactly its own time window, pass rate reflects the final outcome,
and the report is JSON-safe.
"""

import pytest

from harness import (
    Answer,
    ArmCost,
    ArmReport,
    Report,
    ScoreResult,
    Task,
    TaskResult,
    run_arm,
)


def _task(task_id: str = "a") -> Task:
    return Task(
        task_id=task_id,
        instructions="i",
        stub="s",
        test_source="t",
        entry_module="m",
        difficulty="easy",
    )


def _result(
    task_id: str, difficulty: str, passed_1: bool, passed_2: bool | None = None
) -> TaskResult:
    return TaskResult(
        task_id=task_id,
        difficulty=difficulty,
        arm="x",
        model_id="m",
        passed_attempt_1=passed_1,
        passed_attempt_2=passed_2,
        attempt_1_detail="d1",
        attempt_2_detail="d2" if passed_2 is not None else None,
        input_tokens=10,
        output_tokens=5,
    )


def test_pass_rate_at_attempt_one_ignores_a_successful_retry():
    report = ArmReport(
        arm="x",
        task_results=(_result("a", "easy", False, True), _result("b", "easy", True)),
        cost=ArmCost(amount_usd=1.0, call_count=2, unpriced_call_count=0),
    )
    assert report.pass_rate_attempt_1 == 0.5
    assert report.pass_rate_final == 1.0


def test_report_to_dict_is_json_safe_and_matches_the_computed_rates():
    report = Report(
        arms=(
            ArmReport(
                arm="x",
                task_results=(_result("a", "easy", True),),
                cost=ArmCost(amount_usd=0.01, call_count=1, unpriced_call_count=0),
            ),
        )
    )
    payload = report.to_dict()
    assert payload["arms"][0]["pass_rate_final"] == 1.0
    assert payload["arms"][0]["cost_usd"] == 0.01
    assert "x" in report.summary_text()


class _FixedArm:
    name = "x"

    def answer(self, task, *, retry_hint=None):
        return Answer(code="irrelevant", model_id="m", input_tokens=10, output_tokens=5)


class _AlwaysPassScorer:
    def score(self, task, answer):
        return ScoreResult(passed=True, detail="ok")


def test_run_arm_reads_cost_exactly_once_for_the_window_it_actually_ran_in():
    windows = []

    def read_cost(start, end):
        windows.append((start, end))
        return ArmCost(amount_usd=0.42, call_count=3, unpriced_call_count=0)

    report = run_arm(
        [_task("a"), _task("b")], _FixedArm(), _AlwaysPassScorer(), read_cost=read_cost
    )

    assert report.cost.amount_usd == 0.42 and report.cost.call_count == 3
    assert len(report.task_results) == 2
    assert len(windows) == 1
    (start, end) = windows[0]
    assert start <= end
    assert start.tzinfo is not None and end.tzinfo is not None  # UTC-aware, never naive


def test_run_arm_passes_through_an_unpriced_cost_as_none_not_a_fabricated_zero():
    report = run_arm(
        [_task("a")],
        _FixedArm(),
        _AlwaysPassScorer(),
        read_cost=lambda start, end: ArmCost(
            amount_usd=None, call_count=0, unpriced_call_count=1
        ),
    )
    assert report.cost.amount_usd is None


def test_run_task_rejects_a_non_positive_attempt_budget():
    from harness import run_task

    with pytest.raises(ValueError):
        run_task(_task(), _FixedArm(), _AlwaysPassScorer(), max_attempts=0)
