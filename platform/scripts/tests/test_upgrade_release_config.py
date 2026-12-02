"""Portable release inputs retain target state and exclude platform rollout data."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'platform/scripts' / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


config = load('release_config', 'prepare-release-config.py')
state = load('release_state', 'upgrade-state.py')


class ConfigTests(unittest.TestCase):
    def test_old_gitlab_ingress_and_mixed_mode_are_recovered_before_first_update(self):
        fixture = {'outputs': {'release_configuration': {'value': {'gitlab_automation_table': ''}}}, 'resources': [
            {'mode': 'managed', 'type': 'aws_lambda_function', 'name': 'gitlab_webhook', 'instances': [{'attributes': {
                'environment': [{'variables': {'ADP_GITLAB_MODEL_POLICY_ENABLED': 'false', 'ADP_GITLAB_PROJECT_REGISTRY_ENABLED': 'true'}}]}}]},
            {'mode': 'managed', 'type': 'aws_secretsmanager_secret', 'name': 'gitlab_webhook_secret', 'instances': [{'attributes': {'arn': 'retained-secret'}}]},
        ]}
        for portable in ('true', 'false'):
            with self.subTest(portable=portable), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=portable):
                self.assertEqual(state.release_settings(fixture, 'webhook-ingress'), {
                    'gitlab_automation_table': '', 'gitlab_webhook_enabled': True,
                    'gitlab_legacy_webhook_secret_enabled': True,
                    'gitlab_model_policy_enabled': False, 'gitlab_project_registry_enabled': True})
        fixture['outputs']['release_configuration']['value']['gitlab_project_registry_enabled'] = False
        self.assertFalse(state.gitlab_ingress_settings(fixture, fixture['outputs']['release_configuration']['value'])['gitlab_project_registry_enabled'])

    def test_gitlab_native_only_and_invalid_legacy_inputs_remain_distinct(self):
        function = {'mode': 'managed', 'type': 'aws_lambda_function', 'name': 'gitlab_webhook', 'instances': [{'attributes': {'environment': [{'variables': {}}]}}]}
        fixture = {'resources': [function]}
        values = state.gitlab_ingress_settings(fixture, {})
        self.assertTrue(values['gitlab_webhook_enabled'])
        self.assertFalse(values['gitlab_legacy_webhook_secret_enabled'])
        function['instances'][0]['attributes']['environment'][0]['variables']['ADP_GITLAB_MODEL_POLICY_ENABLED'] = 'unknown'
        with self.assertRaisesRegex(ValueError, 'Invalid retained GitLab'):
            state.gitlab_ingress_settings(fixture, {})
        function['instances'][0]['attributes']['environment'][0]['variables'].clear()
        fixture['resources'].append(function)
        with self.assertRaisesRegex(ValueError, 'Ambiguous retained GitLab'):
            state.gitlab_ingress_settings(fixture, {})

    def test_partial_legacy_gitlab_create_retains_its_owned_secret(self):
        fixture = {'resources': [
            {'mode': 'managed', 'type': 'aws_secretsmanager_secret', 'name': 'gitlab_webhook_secret',
             'instances': [{'attributes': {'arn': 'retained-secret'}}]},
        ]}
        values = state.gitlab_ingress_settings(fixture, {})
        self.assertTrue(values['gitlab_webhook_enabled'])
        self.assertTrue(values['gitlab_legacy_webhook_secret_enabled'])
        self.assertFalse(values['gitlab_model_policy_enabled'])
        self.assertFalse(values['gitlab_project_registry_enabled'])
        # An explicit saved disable still goes through the normal plan guard.
        values = state.gitlab_ingress_settings(fixture, {'gitlab_webhook_enabled': False})
        self.assertFalse(values['gitlab_webhook_enabled'])
        self.assertTrue(values['gitlab_legacy_webhook_secret_enabled'])

    def test_explicit_workspace_state_grants_survive_portable_upgrade(self):
        saved = {'superplane_workspace_state_grants': {'reviewed': {
            'role_arn': 'arn:aws:iam::123456789012:role/ADP-Agent-example',
            'org_id': 'example-org', 'workspace_id': 'example-workspace',
        }}}
        fixture = {'resources': [], 'outputs': {'release_configuration': {'value': saved}}}
        with patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true'):
            self.assertEqual(state.release_settings(fixture, 'platform'), saved)

    def test_validation_wiring_survives_source_and_portable_upgrades(self):
        for portable in ('true', 'false'):
            for module, saved in (
                ('gateway', {'enable_codex_validation_route': True,
                             'codex_validation_lambda_invoke_arn': 'arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/arn:aws:lambda:us-east-1:123456789012:function:validation/invocations'}),
                ('webhook-ingress', {'codex_validation_service_endpoint': 'https://fixture.execute-api.us-east-1.amazonaws.com/test/tools/validation',
                                     'task_persona_tools': {'agent-task-gpt-developer': ['repository.read', 'validation.run'],
                                                            'agent-task-cyber': ['cyber.static']},
                                     'task_tool_invoke_resources': ['arn:aws:execute-api:us-east-1:123456789012:fixture/test/POST/tools/validation',
                                                                    'arn:aws:execute-api:us-east-1:123456789012:fixture/test/POST/tools/cyber']}),
            ):
                with self.subTest(portable=portable, module=module), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=portable):
                    fixture = {'resources': [], 'outputs': {'release_configuration': {'value': saved}}}
                    self.assertEqual(state.release_settings(fixture, module), saved)

    def test_gitlab_automation_survives_source_and_portable_upgrades(self):
        for portable in ('true', 'false'):
            for module, saved in (
                ('gateway', {'gitlab_automation_table': 'fixture-gitlab-registry'}),
                ('webhook-ingress', {'gitlab_automation_table': 'fixture-gitlab-registry',
                                    'gitlab_automation_instance': 'https://gitlab.example.test'}),
            ):
                with self.subTest(portable=portable, module=module), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=portable):
                    fixture = {'resources': [], 'outputs': {'release_configuration': {'value': saved}}}
                    self.assertEqual(state.release_settings(fixture, module), saved)

    def test_gitlab_routing_survives_portable_and_legacy_upgrades(self):
        saved = {'gitlab_origin_arn': 'arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/gitlab/123',
                 'gitlab_origin_dns': 'internal-gitlab-123.us-east-1.elb.amazonaws.com'}
        fixture = {'outputs': {'release_configuration': {'value': saved}}}
        for portable in ('true', 'false'):
            with self.subTest(portable=portable), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=portable):
                self.assertEqual(state.release_settings(fixture, 'gateway'), saved)
        # Older releases wired the origin but omitted these output fields.
        legacy = {'resources': [
            {'mode': 'managed', 'type': 'aws_cloudfront_vpc_origin', 'name': 'gitlab',
             'instances': [{'attributes': {'vpc_origin_endpoint_config': [{'arn': saved['gitlab_origin_arn']}]}}]},
            {'mode': 'managed', 'type': 'aws_cloudfront_distribution', 'name': 'frontend',
             'instances': [{'attributes': {'origin': [
                 {'origin_id': 'gateway', 'domain_name': 'internal-gateway.example'},
                 {'origin_id': 'GitLab', 'domain_name': saved['gitlab_origin_dns']}]}}]},
        ]}
        self.assertEqual(state.gitlab_origin_settings(legacy), saved)
        self.assertEqual(state.gitlab_origin_settings({}), {})

    def test_real_bundled_dev_settings_are_replaced_and_pass_foreign_account_gate(self):
        for account, environment, region in (('925091290508', 'dev', 'us-east-1'),
                                              ('111122223333', 'staging', 'eu-west-1')):
            with self.subTest(account=account), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / 'source'
                shutil.copytree(ROOT / 'config/release-defaults', root / 'config/release-defaults')
                shutil.copytree(ROOT / 'environments/dev', root / 'environments' / environment)
                original = (root / 'environments' / environment / 'modules/gateway.tfvars').read_text()
                self.assertIn('879318057152', original)
                config.prepare(root, environment, region)
                for name in ('platform', 'gateway', 'webhook-ingress'):
                    path = root / 'environments' / environment / ('platform.tfvars' if name == 'platform' else f'modules/{name}.tfvars')
                    result = subprocess.run(['bash', '-c', 'source "$1"; terraform_update_var_file "$2" "" "$3"',
                                             'test', str(ROOT / 'platform/scripts/terraform-update.sh'), str(path), account],
                                            text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    content = path.read_text()
                    for forbidden in ('879318057152', 'aws-e/adp', '59o2rakc50', 'qualification_id', 'worker_image_digests', 'retired = true'):
                        self.assertNotIn(forbidden, content)
                    self.assertIn(f'aws_region = "{region}"', content)
                self.assertEqual((Path(temp) / 'original-environment-config/gateway.tfvars').read_text(), original)

    def test_invalid_target_cannot_escape_environment_directory(self):
        for env in ('../dev', '/tmp', ''):
            with self.assertRaises(ValueError):
                config.prepare(ROOT, env, 'us-east-1')

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true')
    def test_account_configuration_retains_qualified_settings(self):
        saved = {'task_api_flags': {'admission': True}, 'task_api_artifact_bucket_name': 'customer-artifacts',
                 'task_api_runtime_bindings': {'qualification_id': 'customer-proof', 'queue_url': 'customer-queue'}}
        self.assertEqual(state.release_settings({'outputs': {'release_configuration': {'value': saved}}}, 'gateway'), saved)
        with self.assertRaises(ValueError):
            state.release_settings({'outputs': {'release_configuration': {'value': {'unexpected': 'value'}}}}, 'gateway')

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true')
    def test_legacy_active_authority_never_silently_reverts_to_portable_defaults(self):
        active = {'resources': [{'mode': 'managed', 'type': 'aws_lambda_function', 'name': 'github_webhook',
                                 'instances': [{'attributes': {'environment': [{'variables': {'AGENT_AUTHORITY_ENABLED': 'true'}}]}}]}]}
        with self.assertRaisesRegex(ValueError, 'original target-specific tfvars'):
            state.release_settings(active, 'webhook-ingress')

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true')
    def test_legacy_engine_target_is_not_inferred_from_tick_state(self):
        def resource(kind, name, attrs):
            return {'mode': 'managed', 'type': kind, 'name': name, 'instances': [{'attributes': attrs}]}
        fixture = {'resources': [resource('aws_lambda_function', 'tick', {'environment': [{'variables': {
            'FEATURE_ORCHESTRATION_ENGINE_ENABLED': 'true', 'BG_ORCH_DISPATCH_REPO': 'customer/project'}}]}),
            resource('aws_db_instance', 'db', {'instance_class': 'db.r6g.large', 'allocated_storage': 100})]}
        self.assertEqual(state.release_settings(fixture, 'gateway'), {'orchestration_engine_enabled': True,
            'rds_instance_class': 'db.r6g.large', 'rds_allocated_storage': 100})

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true')
    def test_upgrade_drops_only_retired_repository_from_saved_configuration(self):
        saved = {'orchestration_dispatch_repo': 'customer/project', 'orchestration_engine_enabled': True,
                 'orchestration_tick_schedule_enabled': True}
        fixture = {'outputs': {'release_configuration': {'value': saved}}}
        self.assertEqual(state.release_settings(fixture, 'gateway'),
                         {'orchestration_engine_enabled': True, 'orchestration_tick_schedule_enabled': True})
        self.assertEqual(saved['orchestration_dispatch_repo'], 'customer/project')
        fixture['outputs']['release_configuration']['value']['unexpected'] = 'unsafe'
        with self.assertRaisesRegex(ValueError, 'Invalid retained gateway release configuration'):
            state.release_settings(fixture, 'gateway')

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true')
    def test_scn_03_fresh_and_preserved_upgrade_have_no_global_repository_target(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'source'
            shutil.copytree(ROOT / 'config/release-defaults', root / 'config/release-defaults')
            shutil.copytree(ROOT / 'environments/dev', root / 'environments/dev')
            config.prepare(root, 'dev', 'us-east-1')
            fresh = (root / 'environments/dev/modules/gateway.tfvars').read_text()
            self.assertNotIn('orchestration_dispatch_repo', fresh)
            self.assertIn('enable_api_gateway', fresh)

        saved = {'orchestration_dispatch_repo': 'example/retired',
                 'orchestration_engine_enabled': True, 'orchestration_tick_schedule_enabled': True}
        fixture = {'outputs': {'release_configuration': {'value': saved}}}
        upgraded = state.release_settings(fixture, 'gateway')
        self.assertEqual(upgraded, {'orchestration_engine_enabled': True, 'orchestration_tick_schedule_enabled': True})
        self.assertNotIn('orchestration_dispatch_repo', upgraded)
        self.assertEqual(saved['orchestration_dispatch_repo'], 'example/retired')

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true')
    def test_legacy_ingestion_permission_retains_exact_customer_queue(self):
        queue = 'arn:aws:sqs:us-east-1:925091290508:customer-knowledge.fifo'
        policy = {'Statement': [{'Sid': 'IngestionSQSPublish', 'Effect': 'Allow',
                                  'Action': ['sqs:SendMessage', 'sqs:GetQueueUrl'], 'Resource': queue}]}
        fixture = {'resources': [{'mode': 'managed', 'type': 'aws_iam_role_policy',
            'name': 'gateway_ingestion_sqs_publish',
            'instances': [{'attributes': {'policy': json.dumps(policy)}}]}]}
        self.assertEqual(state.release_settings(fixture, 'gateway'), {
            'enable_agent_context_sqs': True, 'agent_context_ingestion_queue_arn': queue})
        # #7944: the same statement now rides in the consolidated data managed policy,
        # and sits under the pass-1 legacy carrier mid-cutover; both yield the queue.
        # The other consolidated groups carry no ingestion statement and infer nothing.
        other = {'Statement': [{'Sid': 'CognitoReadUsers', 'Effect': 'Allow', 'Action': ['cognito-idp:ListUsers'],
                                'Resource': 'arn:aws:cognito-idp:us-east-1:925091290508:userpool/us-east-1_abc'}]}
        for kind, name, key in (('aws_iam_policy', 'gateway_role', 'data'),
                                ('aws_iam_role_policy', 'gateway_role_legacy', 'ingestion-sqs-publish')):
            consolidated = {'resources': [
                {'mode': 'managed', 'type': kind, 'name': name,
                 'instances': [{'index_key': key, 'attributes': {'policy': json.dumps(policy)}},
                               {'index_key': 'identity', 'attributes': {'policy': json.dumps(other)}}]}]}
            with self.subTest(kind=kind):
                self.assertEqual(state.release_settings(consolidated, 'gateway'), {
                    'enable_agent_context_sqs': True, 'agent_context_ingestion_queue_arn': queue})
        self.assertNotIn('enable_agent_context_sqs', state.release_settings({'resources': [
            {'mode': 'managed', 'type': 'aws_iam_policy', 'name': 'gateway_role',
             'instances': [{'index_key': 'identity', 'attributes': {'policy': json.dumps(other)}}]}]}, 'gateway'))
        # Explicit retained settings take precedence over legacy inference.
        fixture['outputs'] = {'release_configuration': {'value': {'enable_agent_context_sqs': False}}}
        self.assertEqual(state.release_settings(fixture, 'gateway'), {'enable_agent_context_sqs': False})
        del fixture['outputs']
        for resource in ('*', [queue], 'not-an-arn'):
            policy['Statement'][0]['Resource'] = resource
            fixture['resources'][0]['instances'][0]['attributes']['policy'] = json.dumps(policy)
            with self.subTest(resource=resource), self.assertRaisesRegex(ValueError, 'original target-specific'):
                state.release_settings(fixture, 'gateway')
        self.assertNotIn('enable_agent_context_sqs', state.release_settings({}, 'gateway'))

    def test_output_contract_matches_declared_inputs(self):
        contract = json.loads((ROOT / 'config/release-defaults/preserved-inputs.json').read_text())
        import re
        for module, folder in [('platform', 'platform/infra'), ('gateway', 'modules/gateway/infra'),
                               ('webhook-ingress', 'modules/agent-factory/webhook-ingress/infra')]:
            content = '\n'.join(p.read_text() for p in (ROOT / folder).glob('*.tf'))
            variables = set(re.findall(r'variable "([a-z0-9_]+)"', content))
            self.assertFalse(set(contract[module]) - variables)
            output = (ROOT / folder / 'release-configuration.tf').read_text()
            # A transient hold is a recovery marker, not a retained operator input.
            output = output.split('output "release_configuration" {', 1)[1]
            declared = re.findall(r'^\s+([a-z0-9_]+)\s*=\s*((?:var|module)\.[a-z0-9_.]+)\s*$', output, re.MULTILINE)
            self.assertEqual(len(declared), len(dict(declared)), 'Duplicate retained setting')
            expected = {name: 'var.' + name for name in contract[module]}
            if module == 'platform':
                # This exact resource-derived output keeps a scoped controller
                # apply/rollback and the retained selection in the same plan.
                # The input remains declared and required in the JSON contract.
                expected['enable_network_policy_controller'] = 'module.eks.network_policy_controller_enabled'
            self.assertEqual(dict(declared), expected)

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true')
    def test_portable_upgrade_retains_chat_inputs_omitted_by_older_outputs(self):
        bindings = [{'source': 'chat', 'producer_role': 'arn:aws:iam::111122223333:role/ingest',
                     'chat_supervisor_role': 'arn:aws:iam::111122223333:role/supervisor',
                     'tenant_id': 'customer-org', 'personas': ['chief-of-staff']}]
        expected = {'feature_chat_enabled': True, 'feature_assistant_ui_enabled': False,
                    'model_root_bindings': bindings}
        fixture = {'resources': [
            {'mode': 'managed', 'type': 'aws_ssm_parameter', 'name': name,
             'instances': [{'attributes': {'value': value}}]}
            for name, value in [('feature_chat', 'true'), ('feature_assistant_ui', 'false'),
                                ('model_root_bindings', json.dumps(bindings))]
        ]}
        for outputs in ({}, {'release_configuration': {'value': {}}},
                        {'release_configuration': {'value': {'enable_api_gateway': True}}}):
            with self.subTest(outputs=outputs):
                fixture['outputs'] = outputs
                before = json.dumps(fixture, sort_keys=True)
                self.assertEqual(state.release_settings(fixture, 'gateway'),
                                 {**expected, **outputs.get('release_configuration', {}).get('value', {})})
                self.assertEqual(json.dumps(fixture, sort_keys=True), before)

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true')
    def test_explicit_retained_chat_settings_win_including_disable_and_empty_bindings(self):
        saved = {'feature_chat_enabled': False, 'feature_assistant_ui_enabled': True,
                 'model_root_bindings': []}
        fixture = {'outputs': {'release_configuration': {'value': saved}}, 'resources': [
            {'mode': 'managed', 'type': 'aws_ssm_parameter', 'name': name,
             'instances': [{'attributes': {'value': 'old-value-must-not-override-output'}}]}
            for name in ('feature_chat', 'feature_assistant_ui', 'model_root_bindings')
        ]}
        self.assertEqual(state.release_settings(fixture, 'gateway'), saved)

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true')
    def test_invalid_or_ambiguous_chat_state_refuses_portable_upgrade(self):
        for name, value in [('feature_chat', 'yes'), ('feature_assistant_ui', True),
                            ('model_root_bindings', 'not-json'), ('model_root_bindings', '{}'),
                            ('model_root_bindings', '[1]'), ('model_root_bindings', None)]:
            fixture = {'outputs': {'release_configuration': {'value': {}}}, 'resources': [
                {'mode': 'managed', 'type': 'aws_ssm_parameter', 'name': name,
                 'instances': [{'attributes': {'value': value}}]}
            ]}
            with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                state.release_settings(fixture, 'gateway')
        fixture['resources'][0]['instances'] = [{'attributes': {'value': '[]'}}] * 2
        with self.assertRaisesRegex(ValueError, 'Ambiguous retained chat input'):
            state.release_settings(fixture, 'gateway')

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true')
    def test_chat_recovery_does_not_import_child_module_or_data_parameters(self):
        base = {'mode': 'managed', 'type': 'aws_ssm_parameter', 'name': 'feature_chat',
                'instances': [{'attributes': {'value': 'true'}}]}
        fixture = {'resources': [{**base, 'module': 'module.unrelated'}, {**base, 'mode': 'data'}]}
        self.assertEqual(state.release_settings(fixture, 'gateway'), {})

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='false')
    def test_source_upgrade_keeps_operator_chat_overlay_authoritative(self):
        fixture = {'outputs': {'release_configuration': {'value': {'feature_chat_enabled': False}}},
                   'resources': [{'mode': 'managed', 'type': 'aws_ssm_parameter', 'name': 'feature_chat',
                                  'instances': [{'attributes': {'value': 'false'}}]}]}
        self.assertEqual(state.release_settings(fixture, 'gateway'), {})

    def test_portable_defaults_disable_test_users_and_reject_unsafe_templates_before_writes(self):
        for environment in ('dev', 'staging', 'prod'):
            with self.subTest(environment=environment), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / 'source'
                shutil.copytree(ROOT / 'config/release-defaults', root / 'config/release-defaults')
                shutil.copytree(ROOT / 'environments/dev', root / 'environments' / environment)
                config.prepare(root, environment, 'us-east-1')
                target = root / 'environments' / environment / 'modules/gateway.tfvars'
                self.assertRegex(target.read_text(), r'create_test_users\s*=\s*false')
                before = {p: p.read_bytes() for p in (root / 'environments').rglob('*.tfvars')}
                template = root / 'config/release-defaults/gateway.tfvars'
                template.write_text(template.read_text().replace('create_test_users                  = false',
                                                                'create_test_users                  = true'))
                with self.assertRaisesRegex(ValueError, 'must disable create_test_users'):
                    config.prepare(root, environment, 'us-east-1')
                self.assertEqual(before, {p: p.read_bytes() for p in before})

    @patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG='true')
    def test_legacy_test_admin_is_not_silently_deleted_by_new_defaults(self):
        fixture = {'resources': [{'mode': 'managed', 'type': 'aws_cognito_user', 'name': 'test_admin',
                                 'instances': [{'attributes': {'username': 'test@example.com'}}]}]}
        with self.assertRaisesRegex(ValueError, 'avoid deleting the only administrator'):
            state.release_settings(fixture, 'gateway')
        fixture['outputs'] = {'release_configuration': {'value': {}}}
        with self.assertRaisesRegex(ValueError, 'avoid deleting the only administrator'):
            state.release_settings(fixture, 'gateway')
        fixture['outputs'] = {'release_configuration': {'value': {'create_test_users': True}}}
        self.assertEqual(state.release_settings(fixture, 'gateway'), {'create_test_users': True})

    def test_portable_dev_box_is_off_and_foreign_backend_inputs_are_archived(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'source'
            shutil.copytree(ROOT / 'config/release-defaults', root / 'config/release-defaults')
            shutil.copytree(ROOT / 'environments/dev', root / 'environments/dev')
            modules = root / 'environments/dev/modules'
            names = ('dev-box', 'dev-box-platform', 'dev-box-backend', 'dev-box-platform-backend')
            before = {name: (modules / f'{name}.tfvars').read_bytes() for name in names}
            config.prepare(root, 'dev', 'us-east-1')
            for name in names:
                self.assertFalse((modules / f'{name}.tfvars').exists())
                self.assertEqual((Path(temp) / f'original-environment-config/{name}.tfvars').read_bytes(), before[name])

    def test_dev_box_overlay_refuses_before_replacing_core_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'source'
            shutil.copytree(ROOT / 'config/release-defaults', root / 'config/release-defaults')
            shutil.copytree(ROOT / 'environments/dev', root / 'environments/dev')
            before = {p: p.read_bytes() for p in (root / 'environments').rglob('*.tfvars')}
            (root / 'environments/dev/modules/dev-box.tfvars.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'Ambiguous'):
                config.prepare(root, 'dev', 'us-east-1')
            self.assertEqual(before, {p: p.read_bytes() for p in before})
