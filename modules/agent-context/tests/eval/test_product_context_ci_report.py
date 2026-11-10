"""The workflow checks the trusted manifest instead of a candidate verdict."""

import copy
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/product-context-ci.py"
spec = importlib.util.spec_from_file_location("context_ci_report", SCRIPT)
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


@pytest.fixture
def report():
    _, required = ci.validate_report({}, "qualify", "w1")
    return {"mode": "qualify", "wave": "w1", "required_case_ids": list(required),
            "required_assertions": required,
            "results": [{"case_id": key, "status": "passed", "assertions": dict.fromkeys(ids, True)}
                        for key, ids in required.items()],
            "cleanup": {"status": "passed", "assertions": {"removed": True}}}


def test_workflow_recomputes_verdict_from_complete_assertions(report):
    report["accepted"] = False
    verdict, _ = ci.validate_report(report, "qualify", "w1")
    assert verdict["accepted"]
    assert verdict["counts"]["passed"] == 14


@pytest.mark.parametrize("fault", ["missing_case", "missing_assertion", "fake_counts", "cleanup", "wrong_wave", "invented_manifest"])
def test_workflow_rejects_forged_success(report, fault):
    report = copy.deepcopy(report)
    report["accepted"] = True
    report["counts"] = {"required": 14, "passed": 14}
    if fault == "missing_case":
        report["results"].pop()
    elif fault == "missing_assertion":
        report["results"][0]["assertions"].popitem()
    elif fault == "fake_counts":
        report["results"][0]["status"] = "skipped"
    elif fault == "cleanup":
        report["cleanup"]["assertions"]["removed"] = False
    elif fault == "wrong_wave":
        report["wave"] = "w3"
    else:
        report["required_case_ids"].pop()
    verdict, _ = ci.validate_report(report, "qualify", "w1")
    assert not verdict["accepted"]
