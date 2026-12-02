"""Software development evaluation harness (#9710): dataset + arm + scorer + cost.

Reusable by any ADP coding tool that picks a model or a persona for a task and
wants to know whether that choice keeps accuracy high while saving cost.

A Task is one coding problem. An Arm answers a Task through some real ADP entry
point (a pinned model tier, a routing policy, eventually a persona binding). A
Scorer decides pass/fail from the Arm's answer, with one bounded retry carrying
the real failure back to the Arm -- the same thing a developer does when a test
fails. The Report pulls real recorded cost from the gateway's own usage ledger,
never a second, hand-maintained price table that can drift from what was
actually charged.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class Task:
    """One coding problem: what to show the model, and how to check it."""

    task_id: str
    instructions: str
    stub: str  # starter code shown to the model, exactly as a student would see it
    test_source: str  # hidden tests; never sent to the model, only to the scorer
    entry_module: (
        str  # filename the candidate code is saved as; the import target the test uses
    )
    difficulty: str  # dataset-reported label ("easy"|"medium"|"hard"); never inferred by this harness
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Answer:
    """What an Arm produced for one Task."""

    code: str
    model_id: str | None  # the model that actually answered, as the gateway reports it
    input_tokens: int
    output_tokens: int
    raw_detail: str | None = (
        None  # non-code diagnostic text (timeout, error); reporting only
    )


class Arm(Protocol):
    """One way of answering a Task: a pinned model, a routed policy, eventually a persona binding."""

    name: str

    def answer(self, task: Task, *, retry_hint: str | None = None) -> Answer:
        """retry_hint, when given, is the previous attempt's real failing-test output."""
        ...


@dataclass(frozen=True)
class ScoreResult:
    passed: bool
    detail: str  # pytest's own summary or failure output; never hand-written


class Scorer(Protocol):
    def score(self, task: Task, answer: Answer) -> ScoreResult: ...


@dataclass(frozen=True)
class TaskResult:
    task_id: str
    difficulty: str
    arm: str
    model_id: str | None
    passed_attempt_1: bool
    passed_attempt_2: (
        bool | None
    )  # None when attempt 1 already passed: no retry was taken
    attempt_1_detail: str
    attempt_2_detail: str | None
    input_tokens: int
    output_tokens: int

    @property
    def passed_final(self) -> bool:
        return (
            self.passed_attempt_2
            if self.passed_attempt_2 is not None
            else self.passed_attempt_1
        )


@dataclass(frozen=True)
class ArmCost:
    """Real recorded cost for one arm's run: the sum of the usage ledger's own rows for exactly its time window."""

    amount_usd: float | None
    call_count: int
    unpriced_call_count: int


@dataclass(frozen=True)
class ArmReport:
    arm: str
    task_results: tuple[TaskResult, ...]
    cost: ArmCost

    @property
    def pass_rate_attempt_1(self) -> float:
        return _rate(result.passed_attempt_1 for result in self.task_results)

    @property
    def pass_rate_final(self) -> float:
        return _rate(result.passed_final for result in self.task_results)

    def to_dict(self) -> dict:
        return {
            "arm": self.arm,
            "tasks": len(self.task_results),
            "pass_rate_attempt_1": self.pass_rate_attempt_1,
            "pass_rate_final": self.pass_rate_final,
            "cost_usd": self.cost.amount_usd,
            "call_count": self.cost.call_count,
            "unpriced_call_count": self.cost.unpriced_call_count,
            "results": [
                {
                    "task_id": result.task_id,
                    "difficulty": result.difficulty,
                    "model_id": result.model_id,
                    "passed_attempt_1": result.passed_attempt_1,
                    "passed_attempt_2": result.passed_attempt_2,
                    "passed_final": result.passed_final,
                    "attempt_1_detail": result.attempt_1_detail[:2000],
                    "attempt_2_detail": (result.attempt_2_detail or "")[:2000] or None,
                    "input_tokens": result.input_tokens,
                    "output_tokens": result.output_tokens,
                }
                for result in self.task_results
            ],
        }


@dataclass(frozen=True)
class Report:
    arms: tuple[ArmReport, ...]

    def to_dict(self) -> dict:
        return {"arms": [arm.to_dict() for arm in self.arms]}

    def write(self, path: Path) -> None:
        path.write_text(json.dumps(self.to_dict(), indent=2) + "\n")

    def summary_text(self) -> str:
        lines = [
            f"{'arm':<16} {'tasks':>6} {'pass@1':>8} {'pass@2':>8} {'cost_usd':>10}"
        ]
        for arm in self.arms:
            cost = (
                f"{arm.cost.amount_usd:.4f}"
                if arm.cost.amount_usd is not None
                else "n/a"
            )
            lines.append(
                f"{arm.arm:<16} {len(arm.task_results):>6} {arm.pass_rate_attempt_1:>8.1%} "
                f"{arm.pass_rate_final:>8.1%} {cost:>10}"
            )
        return "\n".join(lines)


def _rate(flags) -> float:
    flags = list(flags)
    return sum(1 for flag in flags if flag) / len(flags) if flags else 0.0


def run_task(
    task: Task, arm: Arm, scorer: Scorer, *, max_attempts: int = 2
) -> TaskResult:
    """One task through one arm: attempt, score, and -- only on failure -- one retry with the real failure text."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    answer = arm.answer(task)
    first = scorer.score(task, answer)
    input_tokens, output_tokens, model_id = (
        answer.input_tokens,
        answer.output_tokens,
        answer.model_id,
    )
    attempt_2_passed, attempt_2_detail = None, None
    if not first.passed and max_attempts >= 2:
        retry = arm.answer(task, retry_hint=first.detail)
        second = scorer.score(task, retry)
        attempt_2_passed, attempt_2_detail = second.passed, second.detail
        input_tokens += retry.input_tokens
        output_tokens += retry.output_tokens
        model_id = retry.model_id or model_id
    return TaskResult(
        task_id=task.task_id,
        difficulty=task.difficulty,
        arm=arm.name,
        model_id=model_id,
        passed_attempt_1=first.passed,
        passed_attempt_2=attempt_2_passed,
        attempt_1_detail=first.detail,
        attempt_2_detail=attempt_2_detail,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


def run_arm(
    tasks: list[Task], arm: Arm, scorer: Scorer, *, read_cost, max_attempts: int = 2
) -> ArmReport:
    """read_cost(start, end) -> ArmCost, called once after all tasks, scoped to exactly this arm's time window.

    `start`/`end` bracket the whole task loop (UTC, timezone-aware). Giving the
    reader the real window means the harness never needs a dedicated
    per-arm principal or a before/after delta to isolate one arm's spend from
    another's or from unrelated concurrent activity.
    """
    started_at = datetime.now(UTC)
    results = tuple(
        run_task(task, arm, scorer, max_attempts=max_attempts) for task in tasks
    )
    ended_at = datetime.now(UTC)
    cost = read_cost(started_at, ended_at)
    return ArmReport(arm=arm.name, task_results=results, cost=cost)
