"""Preservation contracts for older deployments and existing GitHub installs."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("upgrade_state", SCRIPTS / "upgrade-state.py")
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)


def resource(kind, name, attributes, module=""):
    return {"mode": "managed", "type": kind, "name": name, "module": module,
            "instances": [{"attributes": attributes}]}


class PreservationTests(unittest.TestCase):
    def test_internal_task_owners_survive_direct_and_portable_updates(self):
        for portable in ('false', 'true'):
            for module, selected in [('gateway', {'task_api_prerequisites_enabled': True,
                    'task_api_artifact_bucket_name': 'owned', 'task_api_flags': {'admission': True, 'worker': True},
                    'task_api_runtime_bindings': {'queue_url': 'owned'}}),
                    ('webhook-ingress', {'internal_human_tasks_enabled': False, 'internal_human_tasks_admission_ready': False,
                     'internal_task_artifact_bucket_name': 'owned', 'task_api_worker_enabled': True, 'task_api_recovery_enabled': True})]:
                with self.subTest(portable=portable, module=module), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=portable):
                    actual = state.release_settings({'outputs': {'release_configuration': {'value': selected}}}, module)
                    self.assertEqual(actual, selected)

    def test_old_probe_scheduler_preserves_suspend_and_bounds(self):
        fixture = {'outputs': {'release_configuration': {'value': {}}}, 'resources': [
            resource('kubernetes_cron_job_v1', 'persona_model_probe', {'spec': [{'suspend': True, 'schedule': '3 1 * * *',
                'job_template': [{'spec': [{'active_deadline_seconds': 120}]}]}]})]}
        for portable in ('false', 'true'):
            with self.subTest(portable=portable), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=portable):
                self.assertEqual(state.release_settings(fixture, 'webhook-ingress'), {
                    'persona_model_probe_enabled': False, 'persona_model_probe_schedule': '3 1 * * *',
                    'persona_model_probe_deadline_seconds': 120})
        fixture['outputs']['release_configuration']['value']['persona_model_probe_enabled'] = True
        self.assertNotIn('persona_model_probe_enabled', state.probe_scheduler_settings(fixture, fixture['outputs']['release_configuration']['value']))

    def test_worker_explanation_opt_out_survives_source_and_release_upgrades(self):
        for portable in ("false", "true"):
            for enabled in (False, True):
                with self.subTest(portable=portable, enabled=enabled), patch.dict(
                    os.environ, {"ADP_PORTABLE_RELEASE_CONFIG": portable}
                ):
                    retained = {"outputs": {"release_configuration": {"value": {
                        "agent_explanations_enabled": enabled,
                    }}}}
                    self.assertIs(state.release_settings(retained, "webhook-ingress")["agent_explanations_enabled"], enabled)
                    missing = {"outputs": {"release_configuration": {"value": {}}}}
                    self.assertNotIn("agent_explanations_enabled", state.release_settings(missing, "webhook-ingress"))

    def test_resume_does_not_resubmit_completed_eks_access_update(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "integration-before.json").write_text(json.dumps({"account": "123", "environment": "dev"}))
            (root / "eks-access.json").write_text(json.dumps({"publicAccessCidrs": ["203.0.113.10/32"]}))
            with patch.object(state, "aws", side_effect=[{"Account": "123"},
                    {"cluster": {"status": "ACTIVE", "resourcesVpcConfig": {"publicAccessCidrs": ["203.0.113.10/32"]}}}]) as aws:
                state.open_access(SimpleNamespace(directory=directory))
                self.assertEqual(aws.call_count, 2)


    def test_promoted_gateway_layers_keep_immutable_packages_and_retention(self):
        digest = "a" * 64
        layers = {"resources": [
            resource("aws_lambda_layer_version", "pyjwt", {
                "s3_bucket": "adp-terraform-state-123456789012",
                "s3_key": f"adp-releases/sha256/{digest}/pyjwt-py313.zip",
                "layer_name": "bedrockgw-dev-pyjwt-py313", "skip_destroy": True,
            }, "module.lambda_authorizer[0]"),
            resource("aws_lambda_layer_version", "psycopg2", {
                "s3_bucket": "adp-terraform-state-123456789012",
                "s3_key": f"adp-releases/sha256/{digest}/psycopg2-py312.zip",
                "layer_name": "bedrockgw-dev-psycopg2-py312", "skip_destroy": True,
            }, "module.budget_lambda[0]"),
        ]}
        self.assertEqual(state.gateway_layer_settings(layers, "123456789012", "dev"), {
            "pyjwt_layer_s3_key": f"adp-releases/sha256/{digest}/pyjwt-py313.zip",
            "pyjwt_layer_skip_destroy": True,
            "psycopg2_layer_s3_key": f"adp-releases/sha256/{digest}/psycopg2-py312.zip",
            "psycopg2_layer_skip_destroy": True,
        })
        self.assertEqual(state.gateway_layer_settings({}, "123456789012", "dev"), {})

    def test_gateway_layer_preservation_rejects_foreign_or_unknown_artifacts(self):
        layer = resource("aws_lambda_layer_version", "pyjwt", {
            "s3_bucket": "adp-terraform-state-123456789012",
            "s3_key": "lambda-layers/pyjwt-py313.zip",
            "layer_name": "bedrockgw-dev-pyjwt-py313", "skip_destroy": False,
        }, "module.lambda_authorizer[0]")
        self.assertEqual(state.gateway_layer_settings({"resources": [layer]}, "123456789012", "dev"), {
            "pyjwt_layer_s3_key": "lambda-layers/pyjwt-py313.zip", "pyjwt_layer_skip_destroy": False,
        })
        for field, value in (("s3_bucket", "foreign-bucket"), ("s3_key", "other.zip"),
                             ("layer_name", "foreign-layer"), ("skip_destroy", "false")):
            with self.subTest(field=field):
                bad = copy.deepcopy(layer)
                bad["instances"][0]["attributes"][field] = value
                with self.assertRaisesRegex(ValueError, "Cannot preserve installed pyjwt layer"):
                    state.gateway_layer_settings({"resources": [bad]}, "123456789012", "dev")

    def test_preserves_admins_and_cidrs_without_promoting_other_principals(self):
        old = {"resources": [resource("aws_eks_access_entry", "admins", {"principal_arn": "admin"}, "module.eks"),
                             resource("aws_eks_access_entry", "viewer", {"principal_arn": "viewer"}, "module.eks")]}
        cluster = {"resourcesVpcConfig": {"publicAccessCidrs": ["192.0.2.1/32"]}}
        result = state.preserve_access(old, cluster, ["operator", "admin"], ["198.51.100.3/32"])
        self.assertEqual(result["extra_cluster_admin_principal_arns"], ["admin", "operator"])
        self.assertEqual(result["eks_public_access_cidrs"], ["192.0.2.1/32", "198.51.100.3/32"])

    def test_invalid_access_cidr_refuses(self):
        with self.assertRaises(ValueError):
            state.preserve_access({}, {"resourcesVpcConfig": {}}, requested_cidrs=["invalid"])

    def test_private_endpoint_is_not_made_public_by_an_upgrade(self):
        result = state.preserve_access({}, {"resourcesVpcConfig": {"endpointPublicAccess": False, "endpointPrivateAccess": True}})
        self.assertFalse(result["eks_endpoint_public_access"])
        self.assertTrue(result["eks_endpoint_private_access"])

    def capacity(self, live, owned=("subnet-0own1", "subnet-0own2"), zones=None, requested=None):
        # Terraform-owned private subnets plus whatever the live cluster reports.
        platform = {"resources": [resource("aws_subnet", "private", {"id": i}, "module.networking") for i in owned]}
        cluster = {"resourcesVpcConfig": {"subnetIds": list(live)}}
        zones = zones or {"subnet-0extra1": "us-east-1a", "subnet-0extra2": "us-east-1b"}

        def aws(*args):
            if args[:2] == ("ec2", "describe-subnets"):
                asked = args[args.index("--subnet-ids") + 1:]
                return {"Subnets": [{"SubnetId": s, "AvailabilityZone": zones[s]} for s in asked if s in zones]}
            self.fail(f"Unexpected AWS access: {args[:2]}")

        with patch.object(state, "aws", aws):
            return state.retain_capacity_subnets(platform, cluster, requested)

    def test_additional_capacity_subnets_survive_a_routine_update(self):
        # The exhaustion fix is account-specific, so it lives only in live state.
        # Losing it here would shrink the subnet set and re-break pod scheduling.
        result = self.capacity(["subnet-0own1", "subnet-0own2", "subnet-0extra1", "subnet-0extra2"])
        self.assertEqual(result, {"us-east-1a": "subnet-0extra1", "us-east-1b": "subnet-0extra2"})

    def test_cluster_without_additions_exports_no_additional_subnets(self):
        # Every un-opted-in environment must keep planning the set it has today,
        # and must not pay for a describe-subnets call it has no reason to make.
        self.assertEqual(self.capacity(["subnet-0own1", "subnet-0own2"]), {})

    def test_terraform_owned_subnets_are_not_reinterpreted_as_additions(self):
        # They already arrive via private_subnet_ids. Pinning their ids here would
        # double-list them and freeze ids Terraform may legitimately replace.
        result = self.capacity(["subnet-0own1", "subnet-0own2", "subnet-0extra1"],
                               zones={"subnet-0extra1": "us-east-1a"})
        self.assertEqual(result, {"us-east-1a": "subnet-0extra1"})

    def test_subnet_added_during_the_update_run_is_not_dropped_by_the_export(self):
        # The exported tfvars is applied as a -var-file after the repository
        # overlays, so it overrides TF_VAR_ and must carry the operator's request.
        # The request declares the live addition too, which is what an operator
        # extending capacity supplies; omitting it is the refusal case below.
        result = self.capacity(["subnet-0own1", "subnet-0extra1"],
                               zones={"subnet-0extra1": "us-east-1a"},
                               requested={"us-east-1a": "subnet-0extra1",
                                          "us-east-1b": "subnet-0extra9"})
        self.assertEqual(result, {"us-east-1a": "subnet-0extra1", "us-east-1b": "subnet-0extra9"})

    def test_an_export_that_omits_a_live_addition_refuses(self):
        # Fail closed: applying it would remove the subnet from the live cluster and
        # re-break pod scheduling. A stale export is likelier than a deliberate
        # decision to shrink capacity during a routine update.
        with self.assertRaisesRegex(state.capacity_subnets.Refused, "subnet-0extra1"):
            self.capacity(["subnet-0own1", "subnet-0extra1"],
                          zones={"subnet-0extra1": "us-east-1a"},
                          requested={"us-east-1b": "subnet-0extra9"})

    def test_unresolvable_or_conflicting_additional_subnets_refuse(self):
        # Silently dropping either case would shrink the live subnet set.
        with self.assertRaisesRegex(state.capacity_subnets.Refused, "availability zone"):
            self.capacity(["subnet-0extra1", "subnet-0vanished"], zones={"subnet-0extra1": "us-east-1a"})
        self.assertEqual(
            self.capacity(["subnet-0extra1", "subnet-0extra2"],
                          zones={"subnet-0extra1": "us-east-1a", "subnet-0extra2": "us-east-1a"}),
            {"us-east-1a": ["subnet-0extra1", "subnet-0extra2"]})
        # The same subnet claimed under two zones: a subnet lives in exactly one.
        with self.assertRaisesRegex(state.capacity_subnets.Refused, "more than one"):
            self.capacity(["subnet-0extra1", "subnet-0extra2"],
                          zones={"subnet-0extra1": "us-east-1a", "subnet-0extra2": "us-east-1b"},
                          requested={"us-east-1a": "subnet-0extra1", "us-east-1b": "subnet-0extra2",
                                     "us-east-1c": "subnet-0extra1"})

    def test_retains_each_existing_repository_encryption(self):
        old = {"resources": [
            resource("aws_ecr_repository", "main", {"name": "old-kms", "encryption_configuration": [
                {"encryption_type": "KMS", "kms_key": "arn:aws:kms:us-east-1:123456789012:key/existing"}]}, "module.ecr"),
            resource("aws_ecr_repository", "main", {"name": "old-aes", "encryption_configuration": [
                {"encryption_type": "AES256", "kms_key": ""}]}, "module.ecr"),
            resource("aws_ecr_repository", "other", {"name": "unrelated"}, "module.other")]}
        self.assertEqual(state.repository_encryption(old), {
            "old-kms": {"encryption_type": "KMS", "kms_key": "arn:aws:kms:us-east-1:123456789012:key/existing"},
            "old-aes": {"encryption_type": "AES256", "kms_key": None}})

    def test_missing_existing_repository_encryption_key_refuses(self):
        for configuration in ([], [{"encryption_type": "KMS", "kms_key": ""}]):
            old = {"resources": [resource("aws_ecr_repository", "main", {
                "name": "old-repo", "encryption_configuration": configuration}, "module.ecr")]}
            with self.assertRaisesRegex(ValueError, "encryption"):
                state.repository_encryption(old)

    def test_broker_keeps_environment_allowlist_and_token_reference(self):
        result = state.broker_settings({"ALLOWLIST_MODE": "org", "ALLOWED_ORGS": "customer-team",
                                       "ALLOW_OPEN_SIGNUP": "false", "GITHUB_TOKEN_SECRET_ARN": "customer-secret"})
        self.assertEqual(result, {"github_auth_allowlist_mode": "org", "github_auth_allowed_orgs": "customer-team",
                                 "github_auth_allow_open_signup": False, "github_auth_token_secret_arn": "customer-secret"})

    def test_old_broker_open_mode_keeps_login_working(self):
        self.assertTrue(state.broker_settings({"ALLOWLIST_MODE": "open"})["github_auth_allow_open_signup"])
        self.assertFalse(state.broker_settings({"ALLOWLIST_MODE": "org"})["github_auth_allow_open_signup"])

    def factory(self):
        return {"resources": [
            resource("kubernetes_secret", "arc_runner", {"data": {"github_app_installation_id": "456", "github_app_private_key": "DO-NOT-EXPORT"},
                     "metadata": [{"namespace": "customer-runners"}]}, "module.arc_runner[0]"),
            resource("helm_release", "arc_runner_set", {"metadata": [{"values": json.dumps({"githubConfigUrl": "https://github.com/customer/repo"})}]}, "module.arc_runner[0]"),
            resource("aws_dynamodb_table_item", "scaledjob_worker_agent", {})]}

    def test_arc_keeps_org_repo_installation_namespace_and_seed(self):
        result = state.factory_settings(self.factory())
        self.assertEqual(result, {"enable_github_apps": True, "seed_agent_registry": True, "github_org": "customer",
                                 "github_repo": "repo", "github_app_dev_installation_id": "456", "runner_namespace": "customer-runners"})
        self.assertNotIn("DO-NOT-EXPORT", json.dumps(result))

    def test_cannot_recover_arc_config_refuses_instead_of_defaulting_org(self):
        old = self.factory()
        old["resources"] = old["resources"][:1]
        with self.assertRaisesRegex(ValueError, "organization"):
            state.factory_settings(old)

    def test_unconfigured_factory_stays_unconfigured(self):
        result = state.factory_settings({"outputs": {"secrets_prefix": {"value": "adp/customer/gh-app-"}}})
        self.assertFalse(result["enable_github_apps"])
        self.assertEqual(result["github_org"], "customer")

    def test_factory_installed_before_github_setup_can_be_upgraded_again(self):
        result = state.factory_settings({"outputs": {"github_org": {"value": ""}, "secrets_prefix": {"value": ""}}})
        self.assertEqual(result["github_org"], "")
        self.assertFalse(result["enable_github_apps"])

    def test_existing_factory_runner_role_name_is_recovered(self):
        for name in ("adp-dev-agent-runner-role", "adp-dev-agent-factory-runner-role"):
            result = state.factory_settings({"resources": [
                resource("aws_iam_role", "runner", {"name": name}, "module.runner_iam"),
                resource("aws_iam_role", "runner", {"name": "unrelated"}, "module.other")]})
            self.assertEqual(result["runner_role_name"], name)

    def baseline(self):
        return {"secrets": {"app-key": ["version-1"]}, "mappings": {"identity": [
            {"identity_type": {"S": "github_installation_id"}, "identity_value": {"S": "456"}, "org_id": {"S": "customer"}}]}}

    def test_existing_installation_and_credentials_survive_additive_changes(self):
        before = self.baseline()
        after = copy.deepcopy(before)
        after["secrets"]["new-app"] = ["new-version"]
        after["mappings"]["identity"].append({"identity_value": {"S": "789"}})
        state.assert_integrations_preserved(before, after)

    def test_secret_rotation_removal_and_mapping_change_refuse(self):
        before = self.baseline()
        for mutation in (lambda d: d["secrets"].clear(), lambda d: d["secrets"].update({"app-key": ["version-2"]}),
                         lambda d: d["mappings"]["identity"].clear(),
                         lambda d: d["mappings"]["identity"][0].update(org_id={"S": "wrong-tenant"})):
            after = copy.deepcopy(before)
            mutation(after)
            with self.assertRaises(ValueError):
                state.assert_integrations_preserved(before, after)

    def test_snapshot_never_reads_private_keys(self):
        calls = []
        def aws(*args):
            calls.append(args)
            if args[:2] == ("secretsmanager", "list-secrets"):
                return {"SecretList": [{"Name": "adp/dev/tenants/acme/github-app", "ARN": "app-key"}]}
            if args[:2] == ("secretsmanager", "describe-secret"):
                return {"VersionIdsToStages": {"version-1": ["AWSCURRENT"]}}
            self.fail(f"Unexpected secret access: {args[:2]}")
        with patch.object(state, "aws", aws):
            snapshot = state.integration_snapshot({}, "dev")
        self.assertEqual(snapshot["secrets"], {"app-key": ["version-1"]})
        self.assertEqual(len(calls), 2)


class MarkerInitializationUpgradeTests(unittest.TestCase):
    account = "123456789012"
    region = "us-east-1"
    name = "adp/dev/webhook-ingress/marker-signing-key"
    arn = f"arn:aws:secretsmanager:{region}:{account}:secret:{name}-AbCd12"
    version = "12345678-1234-4234-8234-123456789012"
    other_version = "87654321-1234-4234-8234-123456789012"

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.original = {"lineage": "original-webhook-lineage", "resources": [
            resource("aws_secretsmanager_secret", "marker_signing_key", {
                "arn": self.arn, "name": self.name,
                "kms_key_id": f"arn:aws:kms:{self.region}:{self.account}:key/original",
                "tags_all": {"ManagedBy": "terraform", "Purpose": "marker-signing"}})]}
        self.current = copy.deepcopy(self.original)
        self.metadata = {"ARN": self.arn, "Name": self.name,
                         "KmsKeyId": self.original["resources"][0]["instances"][0]["attributes"]["kms_key_id"],
                         "Tags": [{"Key": "ManagedBy", "Value": "terraform"}]}
        self.versions = []
        self.version_pages = None
        self.version_requests = []
        self.scm = {"adp/dev/github-app/key": ["github-current"],
                    "adp/dev/webhook-ingress/secret": ["webhook-current"]}
        self.calls = []
        self.receipt = {"phase": "verified", "secret_arn": self.arn,
                        "state_lineage": self.original["lineage"], "version_id": self.version,
                        "operation_id": self.version, "payload_sha256": "a" * 64}

    def aws(self, *args):
        self.calls.append(args[:2])
        if args[:2] == ("sts", "get-caller-identity"):
            return {"Account": self.account}
        if args[:2] == ("s3api", "get-object"):
            Path(args[-1]).write_text(json.dumps(self.current))
            return {}
        if args[:2] == ("secretsmanager", "list-secrets"):
            return {"SecretList": [{"Name": name, "ARN": "arn:" + name} for name in self.scm]}
        if args[:2] == ("secretsmanager", "describe-secret"):
            if args[-1] == self.arn:
                return copy.deepcopy(self.metadata)
            name = args[-1].removeprefix("arn:")
            return {"VersionIdsToStages": {version: ["AWSCURRENT"] for version in self.scm[name]}}
        if args[:2] == ("secretsmanager", "list-secret-version-ids"):
            self.assertEqual(args[:5], ("secretsmanager", "list-secret-version-ids", "--secret-id", self.arn, "--include-deprecated"))
            self.assertIn(len(args), (5, 7))
            token = None
            if len(args) == 7:
                self.assertEqual(args[5], "--next-token")
                token = args[6]
            self.version_requests.append(token)
            if self.version_pages is not None:
                return {"ARN": self.arn, "Name": self.name, **copy.deepcopy(self.version_pages[token])}
            return {"ARN": self.arn, "Name": self.name, "Versions": copy.deepcopy(self.versions)}
        self.fail(f"Unexpected API operation (secret values and writes are forbidden): {args[:2]}")

    def prepare(self):
        with patch.object(state, "aws", self.aws):
            baseline = state.integration_snapshot({"webhook-ingress": self.original}, "dev")
        baseline.update(account=self.account, environment="dev", modules=["webhook-ingress"],
                        outputs={"webhook-ingress": {}}, broker_function=None)
        (self.root / "integration-before.json").write_text(json.dumps(baseline))
        (self.root / "webhook-ingress-before.tfstate").write_text(json.dumps(self.original))
        return baseline

    def initialize(self):
        self.versions = [{"VersionId": self.version, "VersionStages": ["AWSCURRENT"]}]
        self.save_receipt()

    def save_receipt(self):
        (self.root / "marker-initialization.json").write_text(json.dumps(self.receipt))

    def verify(self):
        with patch.object(state, "aws", self.aws):
            state.verify(SimpleNamespace(directory=str(self.root), require_module=[]))
        return json.loads((self.root / "integration-verification.json").read_text())

    def test_canonical_first_initialization_passes_using_metadata_only(self):
        before = self.prepare()
        self.assertEqual(before["secrets"][self.arn], [])
        self.assertEqual(before["marker_key"]["versions"], [])
        self.initialize()
        result = self.verify()
        self.assertEqual(result["status"], "passed")
        self.assertTrue(result["preserved"])
        self.assertEqual(result["first_marker_initialization"], {"secret_arn": self.arn, "version_id": self.version})
        self.assertNotIn(("secretsmanager", "get-secret-value"), self.calls)
        self.assertEqual(json.loads((self.root / "integration-before.json").read_text()), before)

    def test_unchanged_populated_marker_is_not_reinitialized(self):
        self.initialize()
        self.prepare()
        self.receipt.update(phase="reused")
        self.save_receipt()
        result = self.verify()
        self.assertTrue(result["preserved"])
        self.assertNotIn("first_marker_initialization", result)

    def test_existing_marker_rotation_fails_even_with_verified_receipt(self):
        self.versions = [{"VersionId": self.other_version, "VersionStages": ["AWSCURRENT"]}]
        self.prepare()
        self.initialize()
        with self.assertRaisesRegex(ValueError, "Protected credential version changed"):
            self.verify()

    def test_marker_with_historical_version_cannot_be_recovered_as_first_initialization(self):
        self.versions = [{"VersionId": self.other_version, "VersionStages": []}]
        self.prepare()
        self.initialize()
        with self.assertRaisesRegex(ValueError, "Protected credential version changed"):
            self.verify()

    def test_unexpected_additional_marker_version_fails(self):
        self.prepare()
        self.initialize()
        self.versions.append({"VersionId": self.other_version, "VersionStages": []})
        with self.assertRaisesRegex(ValueError, "Protected credential version changed"):
            self.verify()

    def test_no_receipt_cannot_authorize_a_new_marker_version(self):
        self.prepare()
        self.initialize()
        (self.root / "marker-initialization.json").unlink()
        with self.assertRaisesRegex(ValueError, "Protected credential version changed"):
            self.verify()

    def test_receipt_must_bind_verified_original_owner_and_exact_operation(self):
        self.prepare()
        self.initialize()
        valid = copy.deepcopy(self.receipt)
        for key, value in (("phase", "pending"), ("phase", "reused"), ("secret_arn", "other-arn"),
                           ("state_lineage", "different-lineage"), ("operation_id", self.other_version),
                           ("version_id", self.other_version), ("payload_sha256", "invalid")):
            with self.subTest(field=key, value=value):
                self.receipt = dict(valid, **{key: value})
                self.save_receipt()
                with self.assertRaisesRegex(ValueError, "Protected credential version changed"):
                    self.verify()

    def test_marker_ownership_and_kms_changes_still_fail(self):
        self.prepare()
        self.initialize()
        for kind in ("lineage", "state-kms", "live-kms", "tags"):
            with self.subTest(kind=kind):
                old_state, old_meta = copy.deepcopy(self.current), copy.deepcopy(self.metadata)
                if kind == "lineage":
                    self.current["lineage"] = "other-lineage"
                elif kind == "state-kms":
                    self.current["resources"][0]["instances"][0]["attributes"]["kms_key_id"] = "other-key"
                elif kind == "live-kms":
                    self.metadata["KmsKeyId"] = "other-key"
                else:
                    self.metadata["Tags"] = [{"Key": "ManagedBy", "Value": "another-owner"}]
                with self.assertRaisesRegex(ValueError, "Worker marker ownership, KMS or metadata changed"):
                    self.verify()
                self.current, self.metadata = old_state, old_meta

    def test_github_and_webhook_credential_rotations_still_fail_with_valid_marker_receipt(self):
        self.prepare()
        self.initialize()
        for name in self.scm:
            with self.subTest(secret=name):
                original = self.scm[name]
                self.scm[name] = ["unexpected-rotation"]
                with self.assertRaisesRegex(ValueError, "Protected credential version changed"):
                    self.verify()
                self.scm[name] = original

    def test_failed_followup_preserves_old_success_but_marks_current_receipts_failed(self):
        self.prepare()
        self.verify()
        names = ("integration-verification.json", "module-verification.json")
        originals = {name: (self.root / name).read_bytes() for name in names}
        self.initialize()
        self.versions[0]["VersionId"] = self.other_version
        with self.assertRaisesRegex(ValueError, "Protected credential version changed"):
            self.verify()
        result = json.loads((self.root / names[0]).read_text())
        attempt = self.root / result["attempt"]
        for name in names:
            latest = json.loads((self.root / name).read_text())
            self.assertEqual(latest["status"], "failed")
            self.assertFalse(latest["preserved"])
            self.assertIn("Protected credential version changed", latest["error"])
            self.assertEqual((attempt / ("previous-" + name)).read_bytes(), originals[name])

    def test_current_receipt_is_running_before_first_aws_read(self):
        self.prepare()
        self.verify()
        def interrupted(*args):
            result = json.loads((self.root / "integration-verification.json").read_text())
            self.assertEqual(result["status"], "running")
            self.assertFalse(result["preserved"])
            raise RuntimeError("Metadata read failed")
        with patch.object(state, "aws", interrupted), self.assertRaisesRegex(RuntimeError, "Metadata read failed"):
            state.verify(SimpleNamespace(directory=str(self.root), require_module=[]))
        self.assertEqual(json.loads((self.root / "integration-verification.json").read_text())["status"], "failed")

    def assert_failed_receipts(self):
        for name in ("integration-verification.json", "module-verification.json"):
            current = json.loads((self.root / name).read_text())
            self.assertEqual(current["status"], "failed")
            self.assertFalse(current["preserved"])

    def test_complete_marker_inventory_follows_explicit_tokens_through_empty_pages(self):
        self.version_pages = {
            None: {"Versions": [{"VersionId": self.version, "VersionStages": ["AWSCURRENT"]}], "NextToken": "page-2"},
            "page-2": {"Versions": [], "NextToken": "page-3"},
            "page-3": {"Versions": [{"VersionId": self.other_version, "VersionStages": ["AWSPREVIOUS"]},
                                    {"VersionId": "deprecated-version", "VersionStages": []}]},
        }
        before = self.prepare()
        self.assertEqual(self.version_requests, [None, "page-2", "page-3"])
        self.assertEqual(before["secrets"][self.arn], [self.version])
        self.assertEqual(before["marker_key"]["versions"], [
            {"version_id": self.version, "stages": ["AWSCURRENT"]},
            {"version_id": self.other_version, "stages": ["AWSPREVIOUS"]},
            {"version_id": "deprecated-version", "stages": []},
        ])
        self.version_requests.clear()
        self.assertTrue(self.verify()["preserved"])
        self.assertEqual(self.version_requests, [None, "page-2", "page-3"])
        self.assertNotIn(("secretsmanager", "get-secret-value"), self.calls)

    def test_historical_version_on_later_page_prevents_first_initialization_exception(self):
        self.version_pages = {
            None: {"Versions": [], "NextToken": "page-2"},
            "page-2": {"Versions": [{"VersionId": self.other_version, "VersionStages": []}]},
        }
        self.prepare()
        self.version_pages = None
        self.initialize()
        with self.assertRaisesRegex(ValueError, "Protected credential version changed"):
            self.verify()
        self.assert_failed_receipts()

    def test_repeated_and_cyclic_inventory_tokens_stop_before_replaying_a_page(self):
        self.prepare()
        for cyclic in (False, True):
            with self.subTest(cyclic=cyclic):
                self.version_requests.clear()
                self.version_pages = {
                    None: {"Versions": [], "NextToken": "page-2"},
                    "page-2": {"Versions": [], "NextToken": "page-3" if cyclic else "page-2"},
                    "page-3": {"Versions": [], "NextToken": "page-2"},
                }
                with self.assertRaisesRegex(ValueError, "pagination is invalid"):
                    self.verify()
                self.assertEqual(self.version_requests, [None, "page-2", "page-3"] if cyclic else [None, "page-2"])
                self.assert_failed_receipts()

    def test_malformed_inventory_continuation_tokens_fail_closed(self):
        self.prepare()
        for token in (None, "", "  ", 123, [], {}):
            with self.subTest(token=token):
                self.version_requests.clear()
                self.version_pages = {None: {"Versions": [], "NextToken": token}}
                with self.assertRaisesRegex(ValueError, "pagination is invalid"):
                    self.verify()
                self.assertEqual(self.version_requests, [None])
                self.assert_failed_receipts()

    def test_duplicate_versions_within_or_across_inventory_pages_fail_closed(self):
        self.prepare()
        row = {"VersionId": self.version, "VersionStages": ["AWSCURRENT"]}
        for across_pages in (False, True):
            with self.subTest(across_pages=across_pages):
                self.version_requests.clear()
                self.version_pages = ({None: {"Versions": [row], "NextToken": "page-2"},
                                       "page-2": {"Versions": [row]}} if across_pages else {None: {"Versions": [row, row]}})
                with self.assertRaisesRegex(ValueError, "duplicate versions"):
                    self.verify()
                self.assertEqual(self.version_requests, [None, "page-2"] if across_pages else [None])
                self.assert_failed_receipts()

    def test_every_inventory_page_must_preserve_owner_and_complete_rows(self):
        self.prepare()
        for bad_page in ({"ARN": "other-arn", "Versions": []}, {"Name": "other-key", "Versions": []},
                         {}, {"Versions": None}, {"Versions": [{"VersionStages": []}]}):
            with self.subTest(page=bad_page):
                self.version_requests.clear()
                self.version_pages = {None: {"Versions": [], "NextToken": "page-2"}, "page-2": bad_page}
                with self.assertRaisesRegex(ValueError, "inventory is incomplete or invalid"):
                    self.verify()
                self.assertEqual(self.version_requests, [None, "page-2"])
                self.assert_failed_receipts()


class RetainedEndpointTests(unittest.TestCase):
    account = "123456789012"
    old_url = "https://old.example.com/dev/github"
    new_url = "https://new.example.com/dev/github"

    def retained(self):
        return {"outputs": {"webhook_url": {"value": self.old_url}}, "resources": [
            resource("aws_secretsmanager_secret", "github_app_key", {
                "name": "adp/dev/github-app/key", "id": "secret-id", "kms_key_id": "key-id"}),
            resource("aws_secretsmanager_secret_version", "github_app_key", {"secret_id": "secret-id"}),
            resource("aws_kms_key", "credentials", {"id": "key-id", "arn": "key-arn"}),
            resource("aws_kms_alias", "credentials", {"target_key_id": "key-id"}),
            {"mode": "data", "type": "aws_eks_cluster", "name": "main", "instances": [
                {"attributes": {"id": "old-cluster"}}]},
        ]}

    def installed(self, url=None):
        result = self.retained()
        result["resources"].append(resource("aws_api_gateway_rest_api", "webhook", {"id": "api-id"}))
        result["outputs"]["webhook_url"]["value"] = url or self.old_url
        return result

    def test_credential_remnants_do_not_preserve_deleted_api_outputs(self):
        self.assertEqual(state.integration_outputs(self.retained()), {})

    def test_empty_state_does_not_preserve_stale_outputs(self):
        self.assertEqual(state.integration_outputs({"resources": [], "outputs": {
            "webhook_url": {"value": self.old_url}}}), {})

    def test_any_remaining_nonretained_resource_keeps_endpoint_guard(self):
        for kind in ("aws_api_gateway_rest_api", "aws_lambda_function", "aws_sqs_queue",
                     "aws_secretsmanager_secret"):
            with self.subTest(kind=kind):
                original = self.retained()
                original["resources"].append(resource(kind, "other", {"name": "unrelated"}))
                self.assertEqual(state.integration_outputs(original), {"webhook_url": self.old_url})

    def test_prepare_omits_stale_endpoint_but_keeps_credential_snapshot(self):
        platform = {"outputs": {"eks_cluster_name": {"value": "adp-dev-eks-cluster"}},
                    "resources": [resource("aws_eks_cluster", "main", {"name": "adp-dev-eks-cluster"})]}
        states = {"dev/platform/terraform.tfstate": platform,
                  "dev/modules/webhook-ingress/terraform.tfstate": self.retained()}
        baseline = {"secrets": {"secret-id": ["version-1"]}, "mappings": {}}

        def aws(*args):
            if args[:2] == ("sts", "get-caller-identity"):
                return {"Account": self.account}
            if args[:2] == ("s3api", "list-objects-v2"):
                return {"Contents": [{"Key": key} for key in states]}
            if args[:2] == ("s3api", "get-object"):
                Path(args[-1]).write_text(json.dumps(states[args[args.index("--key") + 1]]))
                return {}
            if args[:2] == ("eks", "describe-cluster"):
                return {"cluster": {"status": "ACTIVE", "resourcesVpcConfig": {
                    "endpointPublicAccess": False, "endpointPrivateAccess": True, "publicAccessCidrs": []}}}
            self.fail(f"Unexpected AWS access: {args[:2]}")

        with tempfile.TemporaryDirectory() as directory, patch.object(state, "aws", aws), \
                patch.object(state, "integration_snapshot", return_value=copy.deepcopy(baseline)):
            state.prepare(SimpleNamespace(directory=directory, account=self.account,
                                          region="us-east-1", environment="dev"))
            saved = json.loads((Path(directory) / "integration-before.json").read_text())
        self.assertEqual(saved["outputs"]["webhook-ingress"], {})
        self.assertEqual(saved["secrets"], baseline["secrets"])
        self.assertIn("webhook-ingress", saved["modules"])

    def verify(self, original, current, rotated=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before = {"account": self.account, "environment": "dev", "modules": ["webhook-ingress"],
                      "outputs": {"webhook-ingress": {"webhook_url": self.old_url}},
                      "secrets": {"secret-id": ["version-1"]}, "mappings": {}, "broker_function": None}
            (root / "integration-before.json").write_text(json.dumps(before))
            (root / "webhook-ingress-before.tfstate").write_text(json.dumps(original))

            def aws(*args):
                if args[:2] == ("sts", "get-caller-identity"):
                    return {"Account": self.account}
                if args[:2] == ("s3api", "get-object"):
                    Path(args[-1]).write_text(json.dumps(current))
                    return {}
                self.fail(f"Unexpected AWS access: {args[:2]}")

            after = {"secrets": {"secret-id": ["version-2" if rotated else "version-1"]}, "mappings": {}}
            with patch.object(state, "aws", aws), patch.object(state, "integration_snapshot", return_value=after):
                state.verify(SimpleNamespace(directory=directory, require_module=["webhook-ingress"]))
            return json.loads((root / "integration-verification.json").read_text())

    def test_old_snapshot_can_verify_new_api_from_retained_credentials(self):
        self.assertTrue(self.verify(self.retained(), self.installed(self.new_url))["preserved"])

    def test_existing_api_endpoint_change_still_refuses(self):
        with self.assertRaisesRegex(ValueError, "Existing integration endpoint changed"):
            self.verify(self.installed(), self.installed(self.new_url))

    def test_existing_api_endpoint_unchanged_passes(self):
        self.assertTrue(self.verify(self.installed(), self.installed())["preserved"])

    def test_recreated_api_cannot_rotate_retained_credentials(self):
        with self.assertRaisesRegex(ValueError, "credential version changed"):
            self.verify(self.retained(), self.installed(self.new_url), rotated=True)


class CapacitySubnetExportTests(unittest.TestCase):
    """The retained subnets have to reach the file the update apply actually reads."""
    account = "111122223333"
    region = "us-east-1"

    def test_update_export_requests_live_cluster_membership_verification(self):
        self.assertEqual(self.exported(["subnet-0own1"])["capacity_existing_cluster"], "adp-test-eks-cluster")

    def exported(self, live, requested=None):
        platform = {"outputs": {"eks_cluster_name": {"value": "adp-test-eks-cluster"}},
                    "resources": [resource("aws_eks_cluster", "main", {"name": "adp-test-eks-cluster"}),
                                  resource("aws_subnet", "private", {"id": "subnet-0own1"}, "module.networking")]}
        key = "test/platform/terraform.tfstate"

        def aws(*args):
            if args[:2] == ("sts", "get-caller-identity"):
                return {"Account": self.account}
            if args[:2] == ("s3api", "list-objects-v2"):
                return {"Contents": [{"Key": key}]}
            if args[:2] == ("s3api", "get-object"):
                Path(args[-1]).write_text(json.dumps(platform))
                return {}
            if args[:2] == ("eks", "describe-cluster"):
                return {"cluster": {"status": "ACTIVE", "resourcesVpcConfig": {
                    "endpointPublicAccess": False, "endpointPrivateAccess": True,
                    "publicAccessCidrs": [], "subnetIds": list(live)}}}
            if args[:2] == ("ec2", "describe-subnets"):
                asked = args[args.index("--subnet-ids") + 1:]
                return {"Subnets": [{"SubnetId": s, "AvailabilityZone": "us-east-1b"} for s in asked]}
            self.fail(f"Unexpected AWS access: {args[:2]}")

        environ = {} if requested is None else {"TF_VAR_additional_private_subnet_ids_by_az": json.dumps(requested)}
        with tempfile.TemporaryDirectory() as directory, patch.object(state, "aws", aws), \
                patch.dict(os.environ, environ, clear=False), \
                patch.object(state, "integration_snapshot", return_value={"secrets": {}, "mappings": {}}):
            state.prepare(SimpleNamespace(directory=directory, account=self.account,
                                          region=self.region, environment="test"))
            return json.loads((Path(directory) / "platform.tfvars.json").read_text())

    def test_update_run_exports_the_live_additional_capacity_subnets(self):
        # platform.tfvars.json is appended as a -var-file after the repository
        # overlays, so what lands here is what the update actually applies.
        exported = self.exported(["subnet-0own1", "subnet-0extra1"])
        self.assertEqual(exported["additional_private_subnet_ids_by_az"], {"us-east-1b": "subnet-0extra1"})

    def test_update_run_without_additions_exports_an_empty_map(self):
        exported = self.exported(["subnet-0own1"])
        self.assertEqual(exported["additional_private_subnet_ids_by_az"], {})

    def test_operator_supplied_subnet_is_carried_into_the_exported_inputs(self):
        exported = self.exported(["subnet-0own1"], requested={"us-east-1b": "subnet-0extra7"})
        self.assertEqual(exported["additional_private_subnet_ids_by_az"], {"us-east-1b": "subnet-0extra7"})


class EnginePreservationTests(unittest.TestCase):
    account = "111122223333"
    region = "eu-west-1"
    queue = "https://sqs.eu-west-1.amazonaws.com/111122223333/customer-submit.fifo"
    scope = "arn:aws:secretsmanager:eu-west-1:111122223333:secret:adp/test/tenants/*"

    def states(self):
        gateway = {"resources": [
            resource("aws_lambda_function", "tick", {"environment": [{"variables": {
                "BG_ORCH_DISPATCH_QUEUE_URL": self.queue, "WEBHOOK_EVENTS_TABLE": "customer-events"}}]}, "module.orchestration_tick[0]"),
            resource("aws_iam_role_policy", "tick", {"policy": json.dumps({"Statement": [
                {"Effect": "Allow", "Action": ["secretsmanager:GetSecretValue"], "Resource": [self.scope]}]})}, "module.orchestration_tick[0]")]}
        webhook = {"resources": [
            resource("aws_sqs_queue", "agent_submit", {"url": self.queue,
                "arn": "arn:aws:sqs:eu-west-1:111122223333:customer-submit.fifo"}),
            resource("aws_dynamodb_table", "webhook_events", {"name": "customer-events",
                "arn": "arn:aws:dynamodb:eu-west-1:111122223333:table/customer-events",
                "server_side_encryption": [{"kms_key_arn": "arn:aws:kms:eu-west-1:111122223333:key/existing"}]})]}
        return gateway, webhook

    def exported(self, gateway, webhook):
        platform = {"outputs": {"eks_cluster_name": {"value": "adp-test-eks-cluster"}},
                    "resources": [resource("aws_eks_cluster", "main", {"name": "adp-test-eks-cluster", "version": "1.35"})]}
        states = {"test/platform/terraform.tfstate": platform,
                  "test/modules/gateway/terraform.tfstate": gateway,
                  "test/modules/webhook-ingress/terraform.tfstate": webhook}
        def aws(*args):
            if args[:2] == ("sts", "get-caller-identity"):
                return {"Account": self.account}
            if args[:2] == ("s3api", "list-objects-v2"):
                return {"Contents": [{"Key": key} for key in states]}
            if args[:2] == ("s3api", "get-object"):
                Path(args[-1]).write_text(json.dumps(states[args[args.index("--key") + 1]]))
                return {}
            if args[:2] == ("eks", "describe-cluster"):
                return {"cluster": {"status": "ACTIVE", "resourcesVpcConfig": {
                    "endpointPublicAccess": False, "endpointPrivateAccess": True, "publicAccessCidrs": []}}}
            self.fail(f"Unexpected AWS access: {args[:2]}")
        with tempfile.TemporaryDirectory() as directory, patch.object(state, "aws", aws), \
                patch.object(state, "integration_snapshot", return_value={"secrets": {}, "mappings": {}}):
            state.prepare(SimpleNamespace(directory=directory, account=self.account, region=self.region, environment="test"))
            exported = json.loads((Path(directory) / "gateway.tfvars.json").read_text())
        return exported

    def test_prepare_keeps_live_dispatch_and_command_bridge_in_exported_gateway_inputs(self):
        gateway, webhook = self.states()
        exported = self.exported(gateway, webhook)
        self.assertEqual(exported["orchestration_dispatch_queue_url"], self.queue)
        self.assertEqual(exported["orchestration_dispatch_queue_arn"], webhook["resources"][0]["instances"][0]["attributes"]["arn"])
        self.assertEqual(exported["orchestration_webhook_events_table"], "customer-events")
        self.assertEqual(exported["orchestration_webhook_events_kms_key_arn"], "arn:aws:kms:eu-west-1:111122223333:key/existing")
        self.assertEqual(exported["orchestration_github_app_secret_arn_pattern"], self.scope)
        self.assertNotIn("orchestration_agent_authority_enabled", exported)

    def test_prepare_preserves_custom_domain_and_accepts_provider_null_aliases(self):
        for aliases in (None, [], ["gateway.example.com"]):
            with self.subTest(aliases=aliases):
                gateway, webhook = self.states()
                gateway["resources"].append(resource("aws_cloudfront_distribution", "frontend", {
                    "aliases": aliases, "origin": [],
                    "viewer_certificate": [{"acm_certificate_arn": "arn:aws:acm:us-east-1:111122223333:certificate/existing"}],
                }))
                exported = self.exported(gateway, webhook)
                if aliases:
                    self.assertEqual(exported["frontend_domain_name"], aliases[0])
                    self.assertEqual(exported["frontend_acm_certificate_arn"],
                                     "arn:aws:acm:us-east-1:111122223333:certificate/existing")
                else:
                    self.assertNotIn("frontend_domain_name", exported)
                    self.assertNotIn("frontend_acm_certificate_arn", exported)
                self.assertEqual(exported["orchestration_dispatch_queue_url"], self.queue)

    def test_prepare_still_refuses_multiple_custom_domains(self):
        gateway, webhook = self.states()
        gateway["resources"].append(resource("aws_cloudfront_distribution", "frontend", {
            "aliases": ["one.example.com", "two.example.com"], "origin": [],
        }))
        with self.assertRaisesRegex(ValueError, "Multiple CloudFront aliases"):
            self.exported(gateway, webhook)

    def api_routing_resources(self):
        return [resource("aws_cloudfront_vpc_origin", "api", {
            "id": "vo-owned-api", "vpc_origin_endpoint_config": [{
                "arn": f"arn:aws:elasticloadbalancing:{self.region}:{self.account}:loadbalancer/app/gateway/abc123"}],
        }, "module.cloudfront"), resource("aws_cloudfront_distribution", "frontend", {
            "origin": [{"origin_id": "frontend", "domain_name": "frontend.s3.amazonaws.com"}, {
                "origin_id": "gateway-vpc-api", "domain_name": f"internal-gateway.{self.region}.elb.amazonaws.com",
                "vpc_origin_config": [{"vpc_origin_id": "vo-owned-api", "origin_read_timeout": 47, "origin_keepalive_timeout": 29}],
            }],
            "ordered_cache_behavior": [{"path_pattern": path, "target_origin_id": "gateway-vpc-api"}
                                       for path in ("/api/*", "/.well-known/*")],
        }, "module.cloudfront")]

    def test_prepare_retains_runtime_api_origin_when_release_configuration_omits_it(self):
        for portable in ("false", "true"):
            with self.subTest(portable=portable), patch.dict(os.environ, {"ADP_PORTABLE_RELEASE_CONFIG": portable}):
                gateway, webhook = self.states()
                gateway["resources"].extend(self.api_routing_resources())
                exported = self.exported(gateway, webhook)
                expected = {"enable_vpc_origin": True,
                            "internal_alb_arn": f"arn:aws:elasticloadbalancing:{self.region}:{self.account}:loadbalancer/app/gateway/abc123",
                            "internal_alb_dns": f"internal-gateway.{self.region}.elb.amazonaws.com",
                            "vpc_origin_read_timeout": 47, "vpc_origin_keepalive_timeout": 29}
                self.assertEqual({name: exported[name] for name in expected}, expected)

    def test_unwired_gateway_does_not_gain_an_api_origin(self):
        self.assertEqual(state.gateway_api_origin_settings({}, self.account, self.region), {})
        self.assertEqual(state.gateway_api_origin_settings({"resources": [
            resource("aws_cloudfront_vpc_origin", "gitlab", {"id": "vo-gitlab"}, "module.cloudfront")
        ]}, self.account, self.region), {})

    def test_legacy_public_api_cannot_be_projected_into_vpc_only_gateway_inputs(self):
        # The child CloudFront module supports this shape, but gateway root
        # deliberately exposes no public ALB input. Do not silently drop it.
        owned = self.api_routing_resources()[1:]
        origin = owned[0]["instances"][0]["attributes"]["origin"][1]
        origin.pop("vpc_origin_config")
        origin["custom_origin_config"] = [{"origin_protocol_policy": "https-only"}]
        with self.assertRaisesRegex(ValueError, "Cannot preserve gateway API routing"):
            state.gateway_api_origin_settings({"resources": owned}, self.account, self.region)

    def test_api_origin_recovery_refuses_missing_ambiguous_or_foreign_bindings(self):
        for case in ("missing_origin", "missing_route", "wrong_target", "wrong_vpc_origin", "duplicate_origin",
                     "duplicate_frontend", "wrong_owner", "foreign_account", "foreign_region", "wrong_dns", "invalid_timeout"):
            with self.subTest(case=case):
                owned = self.api_routing_resources()
                api, frontend = [r["instances"][0]["attributes"] for r in owned]
                if case == "missing_origin":
                    owned.pop(0)
                elif case == "missing_route":
                    frontend["ordered_cache_behavior"].pop()
                elif case == "wrong_target":
                    frontend["ordered_cache_behavior"][1]["target_origin_id"] = "frontend"
                elif case == "wrong_vpc_origin":
                    frontend["origin"][1]["vpc_origin_config"][0]["vpc_origin_id"] = "vo-gitlab"
                elif case == "duplicate_origin":
                    owned.append(copy.deepcopy(owned[0]))
                elif case == "duplicate_frontend":
                    owned.append(copy.deepcopy(owned[1]))
                elif case == "wrong_owner":
                    owned[0]["module"] = "module.unrelated"
                elif case == "foreign_account":
                    api["vpc_origin_endpoint_config"][0]["arn"] = api["vpc_origin_endpoint_config"][0]["arn"].replace(self.account, "999999999999")
                elif case == "foreign_region":
                    api["vpc_origin_endpoint_config"][0]["arn"] = api["vpc_origin_endpoint_config"][0]["arn"].replace(self.region, "us-east-1")
                elif case == "wrong_dns":
                    frontend["origin"][1]["domain_name"] = "localhost"
                elif case == "invalid_timeout":
                    frontend["origin"][1]["vpc_origin_config"][0]["origin_read_timeout"] = True
                with self.assertRaisesRegex(ValueError, "Cannot preserve gateway API routing"):
                    state.gateway_api_origin_settings({"resources": owned}, self.account, self.region)

    def test_unwired_tick_does_not_gain_optional_integration(self):
        gateway, webhook = self.states()
        gateway["resources"][0]["instances"][0]["attributes"]["environment"][0]["variables"] = {}
        gateway["resources"].pop()
        self.assertEqual(state.gateway_engine_settings(gateway, webhook, self.account, self.region, "test"), {})
        self.assertEqual(state.gateway_engine_settings({}, webhook, self.account, self.region, "test"), {})

    def test_missing_ambiguous_or_foreign_resource_refuses_instead_of_clearing_selectors(self):
        for mutation in (lambda w: w["resources"].clear(),
                         lambda w: w["resources"].append(copy.deepcopy(w["resources"][0])),
                         lambda w: w["resources"][0]["instances"][0]["attributes"].update(arn="arn:aws:sqs:eu-west-1:999999999999:queue")):
            gateway, webhook = self.states()
            mutation(webhook)
            with self.assertRaises(ValueError):
                state.gateway_engine_settings(gateway, webhook, self.account, self.region, "test")

    def test_missing_encryption_or_secret_scope_policy_refuses(self):
        gateway, webhook = self.states()
        webhook["resources"][1]["instances"][0]["attributes"]["server_side_encryption"] = []
        with self.assertRaisesRegex(ValueError, "encryption"):
            state.gateway_engine_settings(gateway, webhook, self.account, self.region, "test")
        gateway, webhook = self.states()
        gateway["resources"].pop()
        with self.assertRaisesRegex(ValueError, "tenant-secret scope"):
            state.gateway_engine_settings(gateway, webhook, self.account, self.region, "test")

    def test_wired_table_without_ack_grant_preserves_table_without_enabling_ack(self):
        gateway, webhook = self.states()
        gateway["resources"][1]["instances"][0]["attributes"]["policy"] = json.dumps({"Statement": []})
        result = state.gateway_engine_settings(gateway, webhook, self.account, self.region, "test")
        self.assertEqual(result["orchestration_webhook_events_table"], "customer-events")
        self.assertEqual(result["orchestration_webhook_events_kms_key_arn"], "arn:aws:kms:eu-west-1:111122223333:key/existing")
        self.assertNotIn("orchestration_github_app_secret_arn_pattern", result)
        self.assertFalse(any(key.endswith("enabled") for key in result))

    def test_narrow_existing_ack_scope_is_preserved_exactly(self):
        self.scope = self.scope.removesuffix("*") + "customer/github-app-*"
        gateway, webhook = self.states()
        result = state.gateway_engine_settings(gateway, webhook, self.account, self.region, "test")
        self.assertEqual(result["orchestration_github_app_secret_arn_pattern"], self.scope)

    def test_existing_ack_scope_is_retained_independently_of_table_and_queue(self):
        for variables in ({"BG_ORCH_DISPATCH_QUEUE_URL": self.queue}, {}):
            with self.subTest(variables=variables):
                gateway, webhook = self.states()
                gateway["resources"][0]["instances"][0]["attributes"]["environment"][0]["variables"] = variables
                result = state.gateway_engine_settings(gateway, webhook, self.account, self.region, "test")
                self.assertEqual(result["orchestration_github_app_secret_arn_pattern"], self.scope)
                self.assertNotIn("orchestration_webhook_events_table", result)
                self.assertFalse(any(key.endswith("enabled") for key in result))

    def test_null_environment_variables_remain_unwired(self):
        gateway, webhook = self.states()
        gateway["resources"][0]["instances"][0]["attributes"]["environment"][0]["variables"] = None
        gateway["resources"].pop()
        self.assertEqual(state.gateway_engine_settings(gateway, webhook, self.account, self.region, "test"), {})

    def test_unrepresentable_or_foreign_ack_grants_refuse(self):
        for change in ({"Resource": "*"},
                       {"Resource": self.scope.replace("111122223333", "999999999999")},
                       {"Resource": self.scope.replace("/test/", "/prod/")},
                       {"Resource": [self.scope, self.scope + "/github-app-*"]},
                       {"Resource": []},
                       {"Action": "SecretsManager:GetSecretValue"},
                       {"Action": "*:GetSecretValue"},
                       {"Condition": {"StringEquals": {"aws:PrincipalTag/tenant": "customer"}}},
                       {"Action": ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]}):
            with self.subTest(change=change):
                gateway, webhook = self.states()
                policy = gateway["resources"][1]["instances"][0]["attributes"]
                document = json.loads(policy["policy"])
                document["Statement"][0].update(change)
                policy["policy"] = json.dumps(document)
                with self.assertRaisesRegex(ValueError, "tenant-secret scope"):
                    state.gateway_engine_settings(gateway, webhook, self.account, self.region, "test")


class RequiredFactoryTests(unittest.TestCase):
    def prepare(self, modules=None, org="customer", override="", account="111122223333", roles=(), owned_role=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before = {"account": "111122223333", "modules": modules if modules is not None else ["platform", "gateway", "webhook-ingress"],
                      "broker_settings": {"ALLOWED_ORGS": org}}
            (root / "integration-before.json").write_text(json.dumps(before))
            original = {"environment": "dev", "aws_region": "us-east-1", "enable_github_apps": True,
                        "github_org": "existing-org", "github_app_dev_installation_id": "existing-installation"}
            if owned_role:
                original["runner_role_name"] = owned_role
            target = root / "agent-factory.tfvars.json"
            target.write_text(json.dumps(original))
            args = SimpleNamespace(directory=directory, github_org=override)
            def aws(*args):
                if args == ("sts", "get-caller-identity"):
                    return {"Account": account}
                if args == ("iam", "list-roles") and not owned_role:
                    return {"Roles": [{"RoleName": name} for name in roles]}
                self.fail(f"Unexpected AWS call: {args}")
            with patch.object(state, "aws", side_effect=aws):
                state.prepare_factory(args)
            return original, json.loads(target.read_text())

    def test_missing_factory_installs_without_copying_platform_app_configuration(self):
        _, result = self.prepare()
        self.assertEqual(result["github_org"], "customer")
        self.assertFalse(result["enable_github_apps"])
        self.assertFalse(result["seed_agent_registry"])
        self.assertEqual(result["github_app_dev_installation_id"], "")
        self.assertEqual(result["github_repo"], "")
        self.assertTrue(result["gateway_deployed"])
        self.assertEqual(result["environment"], "dev")

    def test_existing_factory_configuration_is_not_reinitialized(self):
        before, after = self.prepare(modules=["platform", "gateway", "webhook-ingress", "agent-factory"],
                                     owned_role="adp-dev-agent-runner-role")
        self.assertEqual(before, after)

    def test_unoccupied_default_runner_name_is_used(self):
        _, result = self.prepare()
        self.assertEqual(result["runner_role_name"], "adp-dev-agent-runner-role")

    def test_legacy_role_collision_is_avoided_for_missing_and_partial_factory(self):
        for modules in (["platform", "gateway", "webhook-ingress"],
                        ["platform", "gateway", "webhook-ingress", "agent-factory"]):
            before, after = self.prepare(modules=modules, roles=["adp-dev-agent-runner-role"])
            self.assertEqual(after["runner_role_name"], "adp-dev-agent-factory-runner-role")
            if "agent-factory" in modules:
                self.assertEqual({k: v for k, v in after.items() if k != "runner_role_name"}, before)

    def test_owned_alternate_role_is_preserved_on_later_upgrades(self):
        before, after = self.prepare(modules=["platform", "gateway", "webhook-ingress", "agent-factory"],
                                     owned_role="adp-dev-agent-factory-runner-role")
        self.assertEqual(before, after)

    def test_both_unowned_names_occupied_refuses_without_adopting_roles(self):
        with self.assertRaisesRegex(ValueError, "refusing to adopt"):
            self.prepare(roles=["adp-dev-agent-runner-role", "adp-dev-agent-factory-runner-role"])

    def test_missing_dependencies_stop_before_installation(self):
        for modules in (["platform"], ["platform", "gateway"], ["platform", "webhook-ingress"]):
            with self.subTest(modules=modules), self.assertRaisesRegex(ValueError, "prerequisites"):
                self.prepare(modules=modules)

    def test_unconfigured_or_multiple_orgs_do_not_require_upfront_github_setup(self):
        for org in ("", "one,two", "*", "one/two"):
            with self.subTest(org=org):
                _, result = self.prepare(org=org)
                self.assertEqual(result["github_org"], "")
                self.assertFalse(result["enable_github_apps"])
        _, result = self.prepare(org="one,two", override="intended-org")
        self.assertEqual(result["github_org"], "intended-org")
        with self.assertRaisesRegex(ValueError, "ADP_GITHUB_ORG"):
            self.prepare(override="one,two")

    def test_wrong_account_stops_before_installation(self):
        with self.assertRaisesRegex(ValueError, "account differs"):
            self.prepare(account="444455556666")

    def verify(self, deployed):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before = {"account": "111122223333", "environment": "dev", "modules": [], "outputs": {},
                      "secrets": {}, "mappings": {}, "broker_function": None}
            (root / "integration-before.json").write_text(json.dumps(before))
            def aws(*args):
                if args[:2] == ("sts", "get-caller-identity"):
                    return {"Account": before["account"]}
                if args[:2] == ("s3api", "get-object"):
                    self.assertEqual(args[5], "dev/modules/agent-factory/terraform.tfstate")
                    if deployed is None:
                        raise RuntimeError("NoSuchKey")
                    Path(args[-1]).write_text(json.dumps(deployed))
                    return {}
                self.fail(f"Unexpected AWS call: {args[:2]}")
            args = SimpleNamespace(directory=directory, require_module=["agent-factory"])
            with patch.object(state, "aws", side_effect=aws), patch.object(state, "integration_snapshot", return_value=before):
                state.verify(args)
            return json.loads((root / "module-verification.json").read_text())

    def test_required_factory_is_checked_even_when_absent_from_original_snapshot(self):
        result = self.verify({"resources": [resource("aws_sqs_queue", "input", {"name": "factory-queue"})]})
        self.assertEqual(result["required"], ["agent-factory"])
        self.assertEqual(result["verified"], ["agent-factory"])
        self.assertEqual(result["status"], "passed")
        self.assertTrue(result["attempt"].startswith("verification-attempt-"))

    def test_missing_or_empty_required_state_cannot_report_success(self):
        with self.assertRaisesRegex(RuntimeError, "NoSuchKey"):
            self.verify(None)
        with self.assertRaisesRegex(ValueError, "no deployed resources"):
            self.verify({"resources": []})


if __name__ == "__main__":
    unittest.main()
