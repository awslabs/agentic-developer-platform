"""Optional Dev Box selects the existing Crew edge without reviving chat."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "platform/scripts"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


inputs = load("crew_dashboard_inputs", "crew_dashboard_inputs.py")
upgrade = load("crew_upgrade_state", "upgrade-state.py")


def resource(kind, resource_name, **attributes):
    return {"mode": "managed", "type": kind, "name": resource_name, "instances": [{"attributes": attributes}]}


class CrewSelectionTests(unittest.TestCase):
    def test_first_install_selects_cloudfront_without_changing_chat_or_other_modules(self):
        before = {"crew_dashboard_enabled": False, "crew_dashboard_edge": "alb",
                  "feature_chat_enabled": False, "feature_assistant_ui_enabled": False,
                  "gitlab_origin_arn": "retained", "product_profile_enabled": True}
        with tempfile.TemporaryDirectory() as directory:
            saved = Path(directory) / "gateway.tfvars.json"
            saved.write_text(json.dumps(before))
            result = subprocess.run(["python3", str(SCRIPTS / "crew_dashboard_inputs.py"),
                                     "--var-file", str(saved), "--preserved", str(saved)],
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "cloudfront")
            after = json.loads(saved.read_text())
            self.assertEqual({key: after[key] for key in before if not key.startswith("crew_")},
                             {key: value for key, value in before.items() if not key.startswith("crew_")})
            self.assertEqual({key: after[key] for key in inputs.FIELDS}, {
                "crew_dashboard_enabled": True, "crew_dashboard_edge": "cloudfront",
                "crew_dashboard_hostname": "", "crew_dashboard_zone_id": ""})

    def test_existing_customer_alb_choice_is_preserved(self):
        saved = {"crew_dashboard_enabled": True, "crew_dashboard_edge": "alb",
                 "crew_dashboard_hostname": "crew.customer.test", "crew_dashboard_zone_id": "ZCUSTOMER"}
        self.assertEqual(inputs.select(saved), saved)
        self.assertEqual(inputs.select({**saved, "crew_dashboard_enabled": False}), saved)

    def test_incomplete_customer_dns_choice_is_not_guessed(self):
        for value in ({"crew_dashboard_hostname": "crew.customer.test"},
                      {"crew_dashboard_zone_id": "ZCUSTOMER"},
                      {"crew_dashboard_enabled": "true"}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                inputs.select(value)

    def test_dashboard_request_must_be_an_explicit_literal_boolean(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "dev-box.tfvars"
            for text, expected in [("deployment_id = \"box\"\n", "false"),
                                   ("dashboard_enabled = true # selected\n", "true"),
                                   ("dashboard_enabled = false\n", "false")]:
                source.write_text(text)
                result = subprocess.run(["python3", str(SCRIPTS / "crew_dashboard_inputs.py"), "--requested", str(source)],
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)
            for text in ('dashboard_enabled = "true"\n', 'dashboard_enabled = true\ndashboard_enabled = false\n'):
                source.write_text(text)
                result = subprocess.run(["python3", str(SCRIPTS / "crew_dashboard_inputs.py"), "--requested", str(source)],
                                        text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)

    def test_legacy_cloudfront_edge_survives_source_and_portable_upgrades(self):
        fixture = {"outputs": {"release_configuration": {"value": {}}}, "resources": [
            resource("aws_cloudfront_distribution", "crew_dashboard", domain_name="retained.cloudfront.net"),
            resource("aws_ssm_parameter", "feature_crew_dashboard", value="true"),
        ]}
        for portable in ("true", "false"):
            with self.subTest(portable=portable), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=portable):
                self.assertEqual(upgrade.release_settings(fixture, "gateway"), {
                    "crew_dashboard_enabled": True, "crew_dashboard_edge": "cloudfront",
                    "crew_dashboard_hostname": "", "crew_dashboard_zone_id": ""})

    def test_legacy_alb_edge_retains_original_hostname_and_zone(self):
        fixture = {"resources": [
            resource("aws_acm_certificate", "crew_dashboard", domain_name="crew.customer.test"),
            resource("aws_route53_record", "crew_dashboard", name="crew.customer.test", zone_id="ZCUSTOMER"),
        ]}
        self.assertEqual(inputs.retained_settings(fixture), {
            "crew_dashboard_enabled": True, "crew_dashboard_edge": "alb",
            "crew_dashboard_hostname": "crew.customer.test", "crew_dashboard_zone_id": "ZCUSTOMER"})

    def test_saved_edge_and_disabled_flag_are_retained(self):
        saved = {"crew_dashboard_enabled": False, "crew_dashboard_edge": "cloudfront",
                 "crew_dashboard_hostname": "", "crew_dashboard_zone_id": ""}
        fixture = {"outputs": {"release_configuration": {"value": saved}}}
        self.assertEqual(inputs.retained_settings(fixture), saved)
        self.assertEqual(inputs.retained_settings({"resources": [
            resource("aws_ssm_parameter", "feature_crew_dashboard", value="false")]}),
            {"crew_dashboard_enabled": False})
        self.assertEqual(inputs.retained_settings({}), {})

    def test_partial_legacy_edge_is_retained_before_retry(self):
        fixture = {"resources": [
            resource("aws_cloudfront_distribution", "crew_dashboard", domain_name="new.cloudfront.net"),
            resource("aws_ssm_parameter", "feature_crew_dashboard", value="false"),
        ]}
        self.assertIs(inputs.retained_settings(fixture)["crew_dashboard_enabled"], True)

    def test_foreign_nested_resources_do_not_select_root_edge(self):
        nested = resource("aws_cloudfront_distribution", "crew_dashboard", domain_name="other.cloudfront.net")
        nested["module"] = "module.other"
        self.assertEqual(inputs.retained_settings({"resources": [nested]}), {})

    def test_devbox_scope_includes_gateway_only_when_dashboard_selected(self):
        command = 'set -euo pipefail; fail() { echo "$*" >&2; exit 2; }; source "$1"; resolve_deploy_scope; printf "%s,%s,%s,%s" "$DEPLOY_GATEWAY" "$DEPLOY_WEBHOOK" "$DEPLOY_FACTORY" "$DEPLOY_AGENT_CONTEXT"'
        for selected, expected in [("true", "true,false,false,false"), ("false", "false,false,false,false")]:
            result = subprocess.run(["bash", "-c", command, "test", str(SCRIPTS / "upgrade-scope.sh")],
                                    env={**os.environ, "UPDATE_MODE": "true", "DEV_BOX_ONLY": "true",
                                         "DEV_BOX_DASHBOARD": selected, "UPGRADE_MODULES": "platform,gateway,webhook-ingress,agent-factory"},
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, expected)

    def test_gateway_dependency_uses_existing_rollout_and_product_completion(self):
        source = (SCRIPTS / "deploy-all.sh").read_text()
        self.assertLess(source.index('DEV_BOX_DASHBOARD=$(python3'), source.index('resolve_deploy_scope'))
        self.assertLess(source.index('GATEWAY_CREW_EDGE=$(python3'), source.index('if deploy_phase_begin gateway-infra'))
        self.assertLess(source.index('if deploy_phase_begin gateway;'), source.index('if deploy_phase_begin dev-box;'))
        self.assertIn('if [ "$SKIP_FRONTEND" = false ] && [ "$DEPLOY_GATEWAY" = true ]; then', source)
        self.assertIn('"$SCRIPT_DIR/activate-product-profile.py"', source)
        self.assertNotIn('feature_chat_enabled=true', source)


if __name__ == "__main__":
    unittest.main()
