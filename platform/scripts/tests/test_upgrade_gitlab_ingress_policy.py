"""The GitLab route may publish a new snapshot, never replace its serving API."""
import copy
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('gitlab_plan_policy', Path(__file__).resolve().parents[1] / 'upgrade-plan-policy.py')
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)

ACCOUNT = '123456789012'
DEPLOYMENT = 'aws_api_gateway_deployment.webhook'
STAGE = 'aws_api_gateway_stage.dev'
RETAINED = ('aws_api_gateway_resource.github', 'aws_api_gateway_method.post_github',
            'aws_api_gateway_integration.github_webhook', 'aws_api_gateway_resource.agent',
            'aws_api_gateway_resource.agent_trigger', 'aws_api_gateway_method.post_agent_trigger',
            'aws_api_gateway_integration.agent_trigger', 'aws_api_gateway_rest_api_policy.webhook')


def change(address, before, after=None, actions=('no-op',), unknown=None):
    return {'address': address, 'mode': 'managed', 'type': address.split('.')[0],
            'provider_name': 'registry.terraform.io/hashicorp/aws',
            'change': {'actions': list(actions), 'before': before,
                       'after': copy.deepcopy(before if after is None and actions == ('no-op',) else after),
                       'after_unknown': unknown or {}}}


def reference(address, field, target):
    owner = target.rsplit('.', 1)[0]
    return {'address': address.removesuffix('[0]'), 'expressions': {
        field: {'references': sorted({target, owner, owner.removesuffix('[0]')})}}}


def fixture():
    api = {'id': 'originalapi', 'name': 'adp-dev-webhook-ingress', 'root_resource_id': 'root',
           'execution_arn': f'arn:aws:execute-api:us-east-1:{ACCOUNT}:originalapi'}
    role = {'arn': f'arn:aws:iam::{ACCOUNT}:role/adp-dev-webhook-lambda-role'}
    deployment = {'id': 'original-snapshot', 'created_date': '2026-11-22T00:00:00Z',
                  'rest_api_id': api['id'], 'description': '', 'variables': None,
                  'triggers': {'redeployment': 'a' * 40}}
    stage = {'rest_api_id': api['id'], 'stage_name': 'dev', 'deployment_id': deployment['id'],
             'access_log_settings': [{'destination_arn': 'retained-log-group'}],
             'variables': {}, 'web_acl_arn': 'retained-waf'}
    after_deployment = {k: v for k, v in deployment.items() if k not in ('id', 'created_date', 'triggers')}
    after_deployment['triggers'] = {}
    after_stage = {k: v for k, v in stage.items() if k != 'deployment_id'}
    rows = [change('aws_api_gateway_rest_api.webhook', api), change('aws_iam_role.lambda_execution', role),
            change(DEPLOYMENT, deployment, after_deployment, ('create', 'delete'),
                   {'id': True, 'created_date': True, 'triggers': {'redeployment': True}}),
            change(STAGE, stage, after_stage, ('update',), {'deployment_id': True})]
    rows.extend(change(address, {'rest_api_id': api['id'], 'id': address, 'configuration': 'retained'})
                for address in RETAINED)
    additions = {
        'aws_api_gateway_resource.gitlab[0]': {'rest_api_id': api['id'], 'parent_id': 'root', 'path_part': 'gitlab'},
        'aws_api_gateway_method.post_gitlab[0]': {'rest_api_id': api['id'], 'http_method': 'POST', 'authorization': 'NONE'},
        'aws_api_gateway_integration.gitlab_webhook[0]': {'rest_api_id': api['id'], 'http_method': 'POST',
                                                       'integration_http_method': 'POST', 'type': 'AWS_PROXY'},
        'aws_api_gateway_method_settings.throttle_gitlab[0]': {'rest_api_id': api['id'], 'stage_name': 'dev', 'method_path': 'gitlab/POST'},
        'aws_lambda_function.gitlab_webhook[0]': {'function_name': 'adp-dev-gitlab-webhook', 'role': role['arn'], 'handler': 'handler.handler'},
    }
    rows.extend(change(address, None, value, ('create',)) for address, value in additions.items())
    refs = [reference(STAGE, 'deployment_id', DEPLOYMENT + '.id'),
            reference('aws_api_gateway_method.post_gitlab[0]', 'resource_id', 'aws_api_gateway_resource.gitlab[0].id'),
            reference('aws_api_gateway_integration.gitlab_webhook[0]', 'resource_id', 'aws_api_gateway_resource.gitlab[0].id')]
    refs[-1]['expressions'].update(reference('aws_api_gateway_integration.gitlab_webhook[0]', 'uri',
                                           'aws_lambda_function.gitlab_webhook[0].invoke_arn')['expressions'])
    return {'resource_changes': rows, 'configuration': {'root_module': {'resources': refs}},
            'variables': {key: {'value': value} for key, value in {
                'environment': 'dev', 'aws_region': 'us-east-1', 'gitlab_webhook_enabled': True,
                'gitlab_automation_table': 'adp-dev-gitlab-automation'}.items()}}


def row(plan, address):
    return next(item for item in plan['resource_changes'] if item['address'] == address)


class GitlabIngressPlanPolicyTests(unittest.TestCase):
    def assert_blocked(self, plan, account=ACCOUNT):
        self.assertIn(DEPLOYMENT, policy.evaluate(plan, 'webhook-ingress', account)['blocked'])

    def test_additive_native_ingress_replaces_only_deployment_snapshot(self):
        result = policy.evaluate(fixture(), 'webhook-ingress', ACCOUNT)
        self.assertEqual(result, {'routine': [DEPLOYMENT], 'blocked': [], 'protected': []})

    def test_provider_replacement_normalizes_only_unconfigured_empty_description(self):
        # Shape observed in the actual AWS provider replacement plan: refreshed
        # description="", planned description=null, and the entire trigger map
        # is unknown until the new GitLab resource IDs exist.
        plan = fixture()
        deployment = row(plan, DEPLOYMENT)['change']
        deployment['before']['region'] = deployment['after']['region'] = 'us-east-1'
        deployment['after']['description'] = None
        deployment['after'].pop('triggers')
        deployment['after_unknown']['triggers'] = True
        row(plan, STAGE)['change']['after_unknown'].update(
            access_log_settings=[{}], canary_settings=[], tags={}, tags_all={}, variables={})
        definition = {'address': DEPLOYMENT, 'expressions': {'rest_api_id': {
            'references': ['aws_api_gateway_rest_api.webhook.id', 'aws_api_gateway_rest_api.webhook']},
            'triggers': {}}}
        plan['configuration']['root_module']['resources'].append(definition)
        self.assertEqual(policy.evaluate(plan, 'webhook-ingress', ACCOUNT)['blocked'], [])
        for defect in ('old-nonempty', 'new-nonempty', 'unknown', 'configured', 'missing-definition', 'duplicate-definition'):
            with self.subTest(defect=defect):
                changed = copy.deepcopy(plan)
                current = row(changed, DEPLOYMENT)['change']
                definitions = changed['configuration']['root_module']['resources']
                if defect == 'old-nonempty':
                    current['before']['description'] = 'retained description'
                elif defect == 'new-nonempty':
                    current['after']['description'] = 'changed description'
                elif defect == 'unknown':
                    current['after_unknown']['description'] = True
                elif defect == 'configured':
                    definitions[-1]['expressions']['description'] = {'constant_value': None}
                elif defect == 'missing-definition':
                    definitions.pop()
                else:
                    definitions.append(copy.deepcopy(definition))
                self.assert_blocked(changed)

    def test_partial_apply_can_publish_already_created_unchanged_gitlab_routes(self):
        plan = fixture()
        path = 'aws_api_gateway_resource.gitlab[0]'
        for address in (path, 'aws_api_gateway_method.post_gitlab[0]',
                        'aws_api_gateway_integration.gitlab_webhook[0]',
                        'aws_api_gateway_method_settings.throttle_gitlab[0]'):
            change = row(plan, address)['change']
            change['after']['id'] = 'gitlab-resource' if address == path else address
            if address.startswith(('aws_api_gateway_method.post_', 'aws_api_gateway_integration.')):
                change['after']['resource_id'] = 'gitlab-resource'
            change.update(actions=['no-op'], before=copy.deepcopy(change['after']), after_unknown={})
        self.assertEqual(policy.evaluate(plan, 'webhook-ingress', ACCOUNT)['blocked'], [])

    def test_delete_first_delete_only_api_move_and_deposed_snapshot_are_refused(self):
        for defect in ('delete-first', 'delete-only', 'other-api', 'deposed', 'wrong-account', 'wrong-environment'):
            with self.subTest(defect=defect):
                plan = fixture()
                deployment = row(plan, DEPLOYMENT)
                if defect == 'delete-first':
                    deployment['change']['actions'] = ['delete', 'create']
                elif defect == 'delete-only':
                    deployment['change'].update(actions=['delete'], after=None)
                elif defect == 'other-api':
                    deployment['change']['after']['rest_api_id'] = 'other'
                elif defect == 'deposed':
                    deployment['deposed'] = 'old'
                elif defect == 'wrong-environment':
                    plan['variables']['environment']['value'] = 'prod'
                self.assert_blocked(plan, '999999999999' if defect == 'wrong-account' else ACCOUNT)

    def test_every_retained_route_and_policy_must_be_present_and_unchanged(self):
        for address in RETAINED:
            for defect in ('missing', 'update', 'delete', 'unknown'):
                with self.subTest(address=address, defect=defect):
                    plan = fixture()
                    selected = row(plan, address)
                    if defect == 'missing':
                        plan['resource_changes'].remove(selected)
                    elif defect == 'unknown':
                        selected['change']['after_unknown'] = {'configuration': True}
                    else:
                        selected['change']['actions'] = [defect]
                        selected['change']['after'] = None if defect == 'delete' else {'rest_api_id': 'originalapi', 'configuration': 'changed'}
                    self.assert_blocked(plan)

    def test_stage_identity_logging_waf_and_variables_cannot_change(self):
        for key in ('rest_api_id', 'stage_name', 'access_log_settings', 'variables', 'web_acl_arn'):
            with self.subTest(key=key):
                plan = fixture()
                row(plan, STAGE)['change']['after'][key] = 'changed'
                self.assert_blocked(plan)
        plan = fixture()
        row(plan, STAGE)['change']['actions'] = ['create', 'delete']
        self.assert_blocked(plan)

    def test_original_api_and_role_cannot_be_replaced_or_imported(self):
        for address in ('aws_api_gateway_rest_api.webhook', 'aws_iam_role.lambda_execution'):
            for defect in ('replace', 'import', 'duplicate'):
                with self.subTest(address=address, defect=defect):
                    plan = fixture()
                    selected = row(plan, address)
                    if defect == 'replace':
                        selected['change']['actions'] = ['create', 'delete']
                    elif defect == 'import':
                        selected['change']['importing'] = {'id': 'foreign'}
                    else:
                        plan['resource_changes'].append(copy.deepcopy(selected))
                    self.assert_blocked(plan)

    def test_gitlab_cannot_repoint_routes_or_target_a_different_function(self):
        cases = [('aws_api_gateway_resource.gitlab[0]', 'parent_id', 'foreign'),
                 ('aws_api_gateway_resource.gitlab[0]', 'path_part', 'github'),
                 ('aws_api_gateway_method.post_gitlab[0]', 'http_method', 'GET'),
                 ('aws_api_gateway_method.post_gitlab[0]', 'authorization', 'CUSTOM'),
                 ('aws_api_gateway_integration.gitlab_webhook[0]', 'type', 'HTTP_PROXY'),
                 ('aws_api_gateway_integration.gitlab_webhook[0]', 'rest_api_id', 'foreign'),
                 ('aws_api_gateway_method_settings.throttle_gitlab[0]', 'method_path', '*/*'),
                 ('aws_lambda_function.gitlab_webhook[0]', 'role', 'foreign'),
                 ('aws_lambda_function.gitlab_webhook[0]', 'function_name', 'foreign')]
        for address, key, value in cases:
            with self.subTest(address=address, key=key):
                plan = fixture()
                row(plan, address)['change']['after'][key] = value
                self.assert_blocked(plan)
        plan = fixture()
        row(plan, 'aws_api_gateway_resource.gitlab[0]')['change']['actions'] = ['update']
        self.assert_blocked(plan)

    def test_unknown_route_and_stage_targets_require_canonical_references(self):
        for index, field in ((0, 'deployment_id'), (1, 'resource_id'), (2, 'uri'), (2, 'resource_id')):
            with self.subTest(index=index, field=field):
                plan = fixture()
                plan['configuration']['root_module']['resources'][index]['expressions'][field] = {'references': ['var.foreign_target']}
                self.assert_blocked(plan)

    def test_extra_route_changes_and_unrelated_destruction_are_not_authorized(self):
        plan = fixture()
        plan['resource_changes'].append(change('aws_api_gateway_resource.other', None, {'rest_api_id': 'originalapi'}, ('create',)))
        self.assert_blocked(plan)
        plan = fixture()
        plan['resource_changes'].append(change('aws_s3_bucket.retained', {'bucket': 'retained'}, None, ('delete',)))
        result = policy.evaluate(plan, 'webhook-ingress', ACCOUNT)
        self.assertEqual(result['routine'], [DEPLOYMENT])
        self.assertEqual(result['blocked'], ['aws_s3_bucket.retained'])

    def test_native_selection_is_required(self):
        for key, value in (('gitlab_webhook_enabled', False), ('gitlab_automation_table', ''),
                           ('gitlab_automation_table', 'foreign-table')):
            plan = fixture()
            plan['variables'][key]['value'] = value
            self.assert_blocked(plan)


if __name__ == '__main__':
    unittest.main()
