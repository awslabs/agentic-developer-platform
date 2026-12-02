"""Contract checks for source-owned charge lines and page boundaries."""

import copy
import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator


SCHEMA = json.loads((Path(__file__).parent / "usage-evidence-v1.json").read_text())


def usage_page():
    return {
        "schema_version": "usage-evidence-v1", "tenant_id": "tenant-a",
        "project_id": "project-a", "source_stream": "project",
        "source_revision": "source-1", "policy_revision": "policy-1",
        "items": [{
            "tenant_id": "tenant-a", "project_id": "project-a",
            "source_event_id": "event-1", "source_sequence": 1,
            "line_id": "line-1", "adjustment_of": None, "request_id": "request-1",
            "run_id": "run-1", "attempt_id": "attempt-1", "basis": "metered",
            "currency": "USD", "amount_state": "known", "amount": "0",
        }],
        "next_cursor": None, "high_watermark": 1, "complete": True,
    }


class UsageEvidenceSchemaTests(unittest.TestCase):
    def test_page_and_known_zero(self):
        Draft202012Validator.check_schema(SCHEMA)
        self.assertTrue(Draft202012Validator(SCHEMA).is_valid(usage_page()))

    def test_unknown_and_correction(self):
        page = usage_page()
        page["items"][0].update(amount_state="unknown", amount=None)
        self.assertTrue(Draft202012Validator(SCHEMA).is_valid(page))
        page["items"][0].update(basis="settled", adjustment_of="prior-line", amount_state="known", amount="-0.25")
        self.assertTrue(Draft202012Validator(SCHEMA).is_valid(page))
        page.update(source_stream="tenant-reconciliation", project_id=None)
        page["items"][0]["project_id"] = None
        self.assertTrue(Draft202012Validator(SCHEMA).is_valid(page))

    def test_reject_ambiguous_cost_or_scope_and_invalid_cursor(self):
        validator = Draft202012Validator(SCHEMA)
        changes = (
            lambda page: page["items"][0].update(amount_state="unknown", amount="0"),
            lambda page: page["items"][0].update(amount_state="known", amount=None),
            lambda page: page["items"][0].update(amount=0.5),
            lambda page: page["items"][0].update(basis="actual"),
            lambda page: page["items"][0].update(currency="usd"),
            lambda page: page["items"][0].update(project_id=None),
            lambda page: page.update(project_id=None),
            lambda page: page.update(complete=False),
            lambda page: page.update(total_delivery_cost="0"),
            lambda page: page["items"][0].update(prompt="private"),
        )
        for change in changes:
            with self.subTest(change=change):
                page = copy.deepcopy(usage_page())
                change(page)
                self.assertFalse(validator.is_valid(page))


if __name__ == "__main__":
    unittest.main()
