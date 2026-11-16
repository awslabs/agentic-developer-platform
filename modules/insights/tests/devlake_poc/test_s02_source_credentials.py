"""Controlled source-role selection without vault or live AWS operations."""

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest import mock


MODULE = Path(__file__).resolve().parents[2] / "poc/devlake"
ROOT = Path(__file__).resolve().parents[4]


class SourceCredentialsTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(MODULE))
        self.addCleanup(lambda: sys.path.remove(str(MODULE)))
        spec = importlib.util.spec_from_file_location("source_credentials", MODULE / "source_credentials.py")
        self.credentials = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.credentials)
        self.base = "arn:aws:iam::000000000000:role/source-base"
        self.role = "arn:aws:iam::000000000000:role/source-reader"
        self.env = {"GITHUB_ACTIONS": "true",
                    "GITHUB_WORKFLOW": "DevLake POC / independent infrastructure measurement",
                    "GITHUB_REPOSITORY": "aws-e/adp", "GITHUB_REF": "refs/heads/main",
                    "GITHUB_EVENT_NAME": "workflow_dispatch",
                    "ADP_DEVLAKE_ACCOUNT": "000000000000", "ADP_DEVLAKE_SOURCE_BASE_ROLE": self.base,
                    "ADP_DEVLAKE_SOURCE_ROLES": json.dumps({"reader-label": self.role}),
                    "AWS_ACCESS_KEY_ID": "base-key", "AWS_SECRET_ACCESS_KEY": "base-secret",
                    "AWS_SESSION_TOKEN": "base-session", "AWS_PROFILE": "missing-profile",
                    "AWS_SECURITY_TOKEN": "stale-token", "AWS_ROLE_ARN": "unselected-role",
                    "AWS_WEB_IDENTITY_TOKEN_FILE": "/unselected/token",
                    "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://unselected.invalid/credentials",
                    "AWS_SHARED_CREDENTIALS_FILE": "/unselected/credentials",
                    "AWS_CONFIG_FILE": "/unselected/config"}

    def test_publishing_collection_and_scheduled_cleanup_use_selected_roles_without_adp_cred(self):
        for workflow, event in (("DevLake POC", "workflow_dispatch"),
                                ("DevLake POC / independent collection source", "workflow_dispatch"),
                                ("Insights POC artifact finalizer", "schedule"),
                                ("DevLake POC / offline qualification", "workflow_dispatch")):
            environment = {**self.env, "GITHUB_WORKFLOW": workflow, "GITHUB_EVENT_NAME": event,
                           "ADP_DEVLAKE_SOURCE_ROLES": json.dumps({"selected": self.base})}

            def execute(command, **kwargs):
                self.assertEqual(command[0], "aws")
                self.assertNotIn("AWS_PROFILE", kwargs["env"])
                self.assertEqual(kwargs["env"]["AWS_ACCESS_KEY_ID"], "base-key")
                if command[1:3] == ["sts", "get-caller-identity"]:
                    return json.dumps({"Account": "000000000000", "Arn":
                                      "arn:aws:sts::000000000000:assumed-role/source-base/session"})
                self.assertEqual(command[1:3], ["dynamodb", "get-item"])
                return '{"Item": {}}'

            with self.subTest(workflow=workflow, event=event):
                self.assertEqual(self.credentials.broker("selected", "aws", "dynamodb", "get-item",
                                                        environment=environment, execute=execute), '{"Item": {}}')

    def test_untrusted_execution_context_never_reaches_aws(self):
        for change in ({"GITHUB_REPOSITORY": "foreign/adp"}, {"GITHUB_REF": "refs/pull/1/merge"},
                       {"GITHUB_EVENT_NAME": "pull_request"}, {"GITHUB_WORKFLOW": "unselected"},
                       {"GITHUB_ACTIONS": "false"}):
            with self.subTest(change=change), mock.patch.object(self.credentials.subprocess, "check_output") as execute:
                with self.assertRaisesRegex(ValueError, "unavailable"):
                    self.credentials.broker("reader-label", "aws", "dynamodb", "get-item",
                                            environment={**self.env, **change}, execute=execute)
                execute.assert_not_called()

    def test_live_workflows_acquire_oidc_before_broker_and_preserve_pr_permissions(self):
        import yaml

        selected = {
            "devlake-poc.yml": ("publish", "finalize-on-publish-failure"),
            "devlake-poc-collection-source.yml": ("observe",),
            "insights-poc-finalize.yml": ("probe", "billing-reconciliation", "closure-receipt"),
            "devlake-poc-qualify.yml": ("fixture-recovery", "billing-reconciliation", "qualify"),
            "_devlake-poc-window.yml": ("observe",),
            "devlake-poc-operating-source.yml": ("observe",),
        }
        for filename, jobs in selected.items():
            workflow = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
            for name in jobs:
                with self.subTest(workflow=filename, job=name):
                    job = workflow["jobs"][name]
                    environment = {**workflow.get("env", {}), **job.get("env", {})}
                    self.assertEqual(environment["ADP_DEVLAKE_SOURCE_CREDENTIAL_ADAPTER"], "github-oidc")
                    self.assertIn("secrets.ADP_DEVLAKE_SOURCE_ROLES", environment["ADP_DEVLAKE_SOURCE_ROLES"])
                    self.assertEqual(job.get("permissions", workflow["permissions"])["id-token"], "write")
                    credentials = [(index, step) for index, step in enumerate(job["steps"])
                                   if step.get("uses", "").startswith("aws-actions/configure-aws-credentials@")]
                    self.assertTrue(credentials)
                    for index, step in credentials:
                        self.assertEqual(step["with"]["role-to-assume"], environment["ADP_DEVLAKE_SOURCE_BASE_ROLE"])
                        self.assertIs(step["with"]["unset-current-credentials"], True)
                        self.assertIs(step["with"]["force-skip-oidc"], False)
                        if filename == "devlake-poc-qualify.yml" and name == "fixture-recovery" and index == credentials[0][0]:
                            restore = next((position for position, candidate in enumerate(job["steps"])
                                            if candidate.get("name") == "Restore pinned private inputs before fixture preflight"), None)
                            self.assertIsNotNone(restore)
                            self.assertLess(index, restore)
                            self.assertLess(restore, credentials[1][0])
                            self.assertIn("checkpoint_store.py restore-initial", job["steps"][restore]["run"])
                            continue
                        preflight = job["steps"][index + 1]
                        self.assertIn("source_credentials.py", preflight["run"])
                        self.assertEqual(step.get("if"), preflight.get("if"))
                    if filename == "insights-poc-finalize.yml" and name == "probe":
                        self.assertNotIn("if", credentials[0][1])
        publication = yaml.safe_load((ROOT / ".github/workflows/devlake-poc.yml").read_text())
        for name in ("verify", "collection-contracts"):
            permissions = publication["jobs"][name].get("permissions", publication["permissions"])
            self.assertNotIn("id-token", permissions)

    def test_selected_oidc_role_is_verified_and_refreshed_per_operation(self):
        issued = []

        def execute(command, **kwargs):
            session = kwargs["env"]
            self.assertTrue(self.credentials.REMOVED.isdisjoint(session))
            self.assertEqual(session["AWS_EC2_METADATA_DISABLED"], "true")
            if command[1:3] == ["sts", "get-caller-identity"]:
                role = self.base if session["AWS_ACCESS_KEY_ID"] == "base-key" else self.role
                return json.dumps({"Account": "000000000000", "Arn":
                                   f"arn:aws:sts::000000000000:assumed-role/{role.rsplit('/', 1)[-1]}/session"})
            if command[1:3] == ["sts", "assume-role"]:
                self.assertEqual(session["AWS_ACCESS_KEY_ID"], "base-key")
                self.assertEqual(command[command.index("--role-arn") + 1], self.role)
                issued.append(str(len(issued) + 1))
                return json.dumps({"Credentials": {"AccessKeyId": "selected-" + issued[-1],
                                                   "SecretAccessKey": "session-secret", "SessionToken": "session-token"}})
            self.assertEqual(command, ["aws", "s3api", "list-buckets"])
            self.assertEqual(session["AWS_ACCESS_KEY_ID"], "selected-" + issued[-1])
            self.assertNotIn("AWS_PROFILE", session)
            return "checked"

        for _ in range(2):
            self.assertEqual(self.credentials.broker("reader-label", "aws", "s3api", "list-buckets",
                                                     environment=self.env, execute=execute), "checked")
        self.assertEqual(issued, ["1", "2"])
        self.credentials.preflight(self.env, execute=execute)
        self.assertEqual(issued, ["1", "2", "3"])

    def test_wrong_identity_and_label_refuse_before_source_effects(self):
        called = []

        def execute(command, **kwargs):
            called.append(command)
            self.assertTrue(self.credentials.REMOVED.isdisjoint(kwargs["env"]))
            if command[1:3] == ["sts", "get-caller-identity"]:
                return json.dumps({"Account": "000000000000",
                                   "Arn": "arn:aws:sts::000000000000:assumed-role/foreign/session"})
            raise AssertionError("target operation reached")

        with self.assertRaisesRegex(ValueError, "base identity differs"):
            self.credentials.broker("reader-label", "aws", "s3api", "list-buckets",
                                    environment=self.env, execute=execute)
        self.assertEqual(len(called), 1)
        called.clear()
        with self.assertRaisesRegex(ValueError, "not selected"):
            self.credentials.broker("foreign-label", "aws", "s3api", "list-buckets",
                                    environment=self.env, execute=execute)
        self.assertEqual(called, [])
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.credentials.broker("reader-label", "aws", "s3api", "list-buckets",
                                    environment={**self.env, "AWS_SESSION_TOKEN": ""}, execute=execute)

    def test_selected_target_identity_must_match_and_base_role_needs_no_second_assumption(self):
        calls = []

        def execute(command, **kwargs):
            calls.append(command)
            self.assertTrue(self.credentials.REMOVED.isdisjoint(kwargs["env"]))
            if command[1:3] == ["sts", "get-caller-identity"]:
                return json.dumps({"Account": "000000000000", "Arn":
                    "arn:aws:sts::000000000000:assumed-role/source-base/session" if
                    kwargs["env"]["AWS_ACCESS_KEY_ID"] == "base-key" else
                    "arn:aws:sts::000000000000:assumed-role/foreign/session"})
            if command[1:3] == ["sts", "assume-role"]:
                return json.dumps({"Credentials": {"AccessKeyId": "selected-key",
                                                   "SecretAccessKey": "secret", "SessionToken": "token"}})
            return "checked"

        with self.assertRaisesRegex(ValueError, "selected source role differs"):
            self.credentials.broker("reader-label", "aws", "s3api", "list-buckets",
                                    environment=self.env, execute=execute)
        self.assertNotIn(["aws", "s3api", "list-buckets"], calls)
        calls.clear()
        self.assertEqual(self.credentials.broker("base-label", "aws", "s3api", "list-buckets",
            environment={**self.env, "ADP_DEVLAKE_SOURCE_ROLES": json.dumps({"base-label": self.base})},
            execute=execute), "checked")
        self.assertFalse(any(command[1:3] == ["sts", "assume-role"] for command in calls))

    def test_workflow_explicitly_selects_oidc_and_preflights_before_source(self):
        workflow = (ROOT / ".github/workflows/devlake-poc-infrastructure-source.yml").read_text()
        self.assertIn("id-token: write", workflow)
        self.assertIn("role-to-assume: ${{ vars.ADP_DEVLAKE_SOURCE_BASE_ROLE }}", workflow)
        self.assertIn("ADP_DEVLAKE_SOURCE_ROLES: ${{ secrets.ADP_DEVLAKE_SOURCE_ROLES }}", workflow)
        self.assertLess(workflow.index("source_credentials.py"), workflow.index("--config \"$ADP_DEVLAKE_SOURCE_CONFIG\""))
        import publish
        with mock.patch.dict("os.environ", {"ADP_DEVLAKE_SOURCE_CREDENTIAL_ADAPTER": "github-oidc"}):
            with mock.patch("source_credentials.broker", return_value="checked") as selected:
                self.assertEqual(publish.broker("reader-label", "aws", "sts", "get-caller-identity"), "checked")
                selected.assert_called_once_with("reader-label", "aws", "sts", "get-caller-identity")
        with mock.patch.dict("os.environ", {"ADP_DEVLAKE_SOURCE_CREDENTIAL_ADAPTER": "unknown"}):
            with self.assertRaisesRegex(ValueError, "unsupported"):
                publish.broker("reader-label", "aws", "sts", "get-caller-identity")
        with mock.patch.dict("os.environ", {"ADP_DEVLAKE_SOURCE_CREDENTIAL_ADAPTER": ""}):
            with mock.patch.object(publish.subprocess, "check_output", return_value="checked") as native:
                self.assertEqual(publish.broker("reader-label", "aws", "sts", "get-caller-identity"), "checked")
                self.assertEqual(native.call_args.args[0][:6], ["adp-cred", "assume", "--service", "aws",
                                                              "--label", "reader-label"])


if __name__ == "__main__":
    unittest.main()
