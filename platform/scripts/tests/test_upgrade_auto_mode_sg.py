"""Saved-plan ownership proof for retiring the redundant Auto Mode SG rule."""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'upgrade-plan-policy.py'
spec = importlib.util.spec_from_file_location('auto_mode_policy', SCRIPT)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)

ACCOUNT = '123456789012'
REGION = 'us-east-1'
PREFIX = 'module.api_gateway[0].'
EDGE = PREFIX + 'aws_security_group_rule.alb_from_vpc_link'
RETIRED = EDGE + '["0"]'
RETAINED = EDGE + '["1"]'
SOURCE = PREFIX + 'aws_security_group.vpc_link'
FRONTEND = 'sg-00000000000000001'
BACKEND = 'sg-00000000000000002'
VPC_LINK = 'sg-00000000000000003'
VPC = 'vpc-00000000000000001'
CLUSTER = 'adp-dev-eks-cluster'
ALB = f'arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:loadbalancer/app/example/0123456789abcdef'
PROVIDER = 'registry.terraform.io/hashicorp/aws'
PLATFORM_DATA = 'data.terraform_remote_state.platform'
ALB_DATA = PREFIX + 'data.aws_lb.edge_ingress[0]'
SG_DATA = PREFIX + f'data.aws_security_group.edge_ingress["{FRONTEND}"]'
PUBLIC_RULE = 'sgr-00000000000000501'
INVENTORY_DATA = PREFIX + f'data.aws_vpc_security_group_rules.edge_frontend["{FRONTEND}"]'
RULE_DATA = PREFIX + f'data.aws_vpc_security_group_rule.edge_frontend["{PUBLIC_RULE}"]'
OWNER_TAGS = {'eks:eks-cluster-name': CLUSTER, 'ingress.eks.amazonaws.com/stack': 'adp-gateway/bedrockgateway'}


def resource(address, kind, values, mode='managed', provider=PROVIDER):
    return {'address': address, 'mode': mode, 'type': kind, 'provider_name': provider,
            'values': copy.deepcopy(values)}


def change(address, kind, values, actions=('no-op',), previous=None):
    item = resource(address, kind, values)
    item.pop('values')
    item['module_address'] = PREFIX[:-1]
    item['change'] = {'actions': list(actions), 'before': copy.deepcopy(values),
                      'after': None if actions == ('delete',) else copy.deepcopy(values), 'after_unknown': {}}
    if previous:
        item['previous_address'] = previous
    return item


def rule(target, suffix):
    return {'id': 'sgrule-' + suffix, 'security_group_rule_id': 'sgr-' + suffix.zfill(17),
            'security_group_id': target, 'source_security_group_id': VPC_LINK,
            'type': 'ingress', 'protocol': 'tcp', 'from_port': 80, 'to_port': 80,
            'self': False, 'cidr_blocks': None, 'ipv6_cidr_blocks': None, 'prefix_list_ids': None,
            'description': 'Allow inbound from API Gateway VPC Link v2 (Issue #42)', 'region': REGION}


def plan_fixture():
    source = {'id': VPC_LINK, 'arn': f'arn:aws:ec2:{REGION}:{ACCOUNT}:security-group/{VPC_LINK}',
              'owner_id': ACCOUNT, 'vpc_id': VPC, 'ingress': [], 'egress': []}
    records = [resource(PLATFORM_DATA, 'terraform_remote_state', {
        'backend': 's3', 'config': {'bucket': f'adp-terraform-state-{ACCOUNT}',
                                   'key': 'dev/platform/terraform.tfstate', 'region': REGION},
        'outputs': {'eks_cluster_name': CLUSTER, 'vpc_id': VPC}}, 'data', 'terraform.io/builtin/terraform')]
    records.append(resource(ALB_DATA, 'aws_lb', {
        'arn': ALB, 'internal': True, 'load_balancer_type': 'application', 'vpc_id': VPC,
        'security_groups': [FRONTEND, BACKEND], 'tags': OWNER_TAGS, 'region': REGION}, 'data'))
    for group, owner in ((FRONTEND, 'ManagedLBSecurityGroup'), (BACKEND, 'ManagedBackendSecurityGroup')):
        records.append(resource(PREFIX + f'data.aws_security_group.edge_ingress["{group}"]', 'aws_security_group', {
            'id': group, 'arn': f'arn:aws:ec2:{REGION}:{ACCOUNT}:security-group/{group}',
            'vpc_id': VPC, 'region': REGION,
            'tags': {**OWNER_TAGS, 'ingress.eks.amazonaws.com/resource': owner}}, 'data'))
    records.append(resource(INVENTORY_DATA, 'aws_vpc_security_group_rules', {
        'filter': [{'name': 'group-id', 'values': [FRONTEND]}], 'ids': [PUBLIC_RULE], 'region': REGION}, 'data'))
    records.append(resource(RULE_DATA, 'aws_vpc_security_group_rule', {
        'id': PUBLIC_RULE, 'security_group_rule_id': PUBLIC_RULE,
        'arn': f'arn:aws:ec2:{REGION}:{ACCOUNT}:security-group-rule/{PUBLIC_RULE}',
        'security_group_id': FRONTEND, 'is_egress': False, 'ip_protocol': 'tcp',
        'from_port': 80, 'to_port': 80, 'cidr_ipv4': '0.0.0.0/0', 'cidr_ipv6': None,
        'prefix_list_id': None, 'referenced_security_group_id': None, 'region': REGION}, 'data'))
    # Terraform normally keeps fully refreshed data only in prior_state.
    return {'variables': {key: {'value': val} for key, val in {
                'environment': 'dev', 'aws_region': REGION, 'internal_alb_arn': ALB,
                'alb_security_group_ids': [FRONTEND, BACKEND]}.items()},
            'planned_values': {'root_module': {}},
            'prior_state': {'values': {'root_module': {'resources': [records[0]],
                'child_modules': [{'address': PREFIX[:-1], 'resources': records[1:]}]}}},
            'resource_changes': [change(RETIRED, 'aws_security_group_rule', rule(FRONTEND, '101'), ('delete',), EDGE + '[0]'),
                                 change(RETAINED, 'aws_security_group_rule', rule(BACKEND, '102'), previous=EDGE + '[1]'),
                                 change(SOURCE, 'aws_security_group', source),
                                 change(PREFIX + 'aws_security_group_rule.internal_plane_alb_from_vpc_link[0]',
                                        'aws_security_group_rule', rule('sg-00000000000000004', '104'))],
            'resource_drift': []}


def get_change(plan, address):
    return next(item for item in plan['resource_changes'] if item['address'] == address)


def get_data(plan, address):
    root = plan['prior_state']['values']['root_module']
    return next(item for item in root['resources'] + root['child_modules'][0]['resources']
                if item['address'] == address)


def data_change(plan, address):
    item = get_data(plan, address)
    changed = {key: val for key, val in item.items() if key != 'values'}
    if address.startswith(PREFIX):
        changed['module_address'] = PREFIX[:-1]
    changed['change'] = {'actions': ['no-op'], 'before': copy.deepcopy(item['values']),
                         'after': copy.deepcopy(item['values']), 'after_unknown': {}}
    return changed


class AutoModeRetirementTests(unittest.TestCase):
    def assert_allowed(self, plan, module='gateway'):
        before = copy.deepcopy(plan)
        result = policy.evaluate(plan, module, ACCOUNT)
        self.assertEqual(result, {'routine': [RETIRED], 'blocked': [], 'protected': []})
        self.assertEqual(plan, before, 'Validation must not modify the plan')

    def assert_refused(self, plan):
        result = policy.evaluate(plan, 'gateway', ACCOUNT)
        self.assertIn(RETIRED, result['blocked'])
        self.assertIn(RETIRED, result['protected'])
        self.assertNotIn(RETIRED, result['routine'])

    def test_known_original_frontend_only_is_routine_in_each_gateway_stage(self):
        for module in ('gateway', 'gateway-alb-wire', 'gateway-final'):
            with self.subTest(module=module):
                self.assert_allowed(plan_fixture(), module)

    def test_other_module_does_not_receive_exception(self):
        for module in ('platform', 'gitlab', 'webhook-ingress', 'agent-factory'):
            self.assertIn(RETIRED, policy.evaluate(plan_fixture(), module, ACCOUNT)['blocked'])

    def test_known_data_in_planned_values_is_also_supported(self):
        plan = plan_fixture()
        plan['planned_values'] = plan['prior_state'].pop('values')
        self.assert_allowed(plan)

    def test_equal_data_in_both_views_is_supported(self):
        plan = plan_fixture()
        plan['planned_values'] = copy.deepcopy(plan['prior_state']['values'])
        self.assert_allowed(plan)
        plan['planned_values']['root_module']['resources'][0]['values']['outputs']['eks_cluster_name'] = 'other'
        self.assert_refused(plan)

    def test_data_no_op_requires_matching_known_after(self):
        plan = plan_fixture()
        known = data_change(plan, SG_DATA)
        plan['resource_changes'].append(known)
        self.assert_allowed(plan)
        known['change']['after']['arn'] = 'other-account'
        self.assert_refused(plan)

    def test_deferred_permission_and_owner_masks_are_not_known_proof(self):
        for address, mask in ((ALB_DATA, {'tags': True}), (ALB_DATA, {'internal': True}),
                              (RULE_DATA, {'cidr_ipv4': True}), (INVENTORY_DATA, {'ids': True}),
                              (SG_DATA, {'tags': {'eks:eks-cluster-name': True}}),
                              (PLATFORM_DATA, {'outputs': {'vpc_id': True}})):
            with self.subTest(address=address, mask=mask):
                plan = plan_fixture()
                item = data_change(plan, address)
                item['change']['after_unknown'] = mask
                plan['resource_changes'].append(item)
                self.assert_refused(plan)

    def test_original_indexes_survive_reversed_and_sixteen_group_lists(self):
        for count in (2, 16):
            with self.subTest(count=count):
                plan = plan_fixture()
                groups = [BACKEND] + ['sg-' + str(100 + n).zfill(17) for n in range(count - 2)] + [FRONTEND]
                plan['variables']['alb_security_group_ids']['value'] = groups
                get_data(plan, ALB_DATA)['values']['security_groups'] = groups
                template = get_data(plan, PREFIX + f'data.aws_security_group.edge_ingress["{BACKEND}"]')
                for group in groups[1:-1]:
                    extra = copy.deepcopy(template)
                    extra['address'] = PREFIX + f'data.aws_security_group.edge_ingress["{group}"]'
                    extra['values'].update(id=group, arn=f'arn:aws:ec2:{REGION}:{ACCOUNT}:security-group/{group}')
                    plan['prior_state']['values']['root_module']['child_modules'][0]['resources'].append(extra)
                plan['resource_changes'] = [item for item in plan['resource_changes'] if not item['address'].startswith(EDGE)]
                for index, group in enumerate(groups):
                    plan['resource_changes'].append(change(
                        EDGE + f'["{index}"]', 'aws_security_group_rule', rule(group, str(201 + index)),
                        ('delete',) if group == FRONTEND else ('no-op',), EDGE + f'[{index}]'))
                result = policy.evaluate(plan, 'gateway', ACCOUNT)
                self.assertEqual(result, {'routine': [EDGE + f'["{count - 1}"]'], 'blocked': [], 'protected': []})

    def test_missing_unknown_pending_or_mismatched_data_is_refused(self):
        for address in (PLATFORM_DATA, ALB_DATA, SG_DATA, INVENTORY_DATA, RULE_DATA,
                        PREFIX + f'data.aws_security_group.edge_ingress["{BACKEND}"]'):
            for mutation in ('missing', 'unknown', 'pending', 'duplicate', 'wrong_mode', 'wrong_provider', 'wrong_type'):
                with self.subTest(address=address, mutation=mutation):
                    plan = plan_fixture()
                    item = get_data(plan, address)
                    if mutation == 'missing':
                        item['address'] += '.missing'
                    elif mutation in ('unknown', 'pending'):
                        changed = data_change(plan, address)
                        changed['change'].update(actions=['read'] if mutation == 'pending' else ['no-op'],
                                                 after_unknown={'tags': {'owner': True}} if mutation == 'unknown' else {})
                        plan['resource_changes'].append(changed)
                    elif mutation == 'duplicate':
                        plan['prior_state']['values']['root_module']['resources'].append(copy.deepcopy(item))
                    else:
                        item[{'wrong_mode': 'mode', 'wrong_provider': 'provider_name', 'wrong_type': 'type'}[mutation]] = 'other'
                    self.assert_refused(plan)

    def test_original_platform_binding_is_required(self):
        for field, val in (('bucket', 'other'), ('key', 'prod/platform/terraform.tfstate'), ('region', 'us-west-2')):
            plan = plan_fixture()
            get_data(plan, PLATFORM_DATA)['values']['config'][field] = val
            self.assert_refused(plan)
        for field, val in (('eks_cluster_name', 'other-cluster'), ('vpc_id', 'vpc-00000000000000009')):
            plan = plan_fixture()
            get_data(plan, PLATFORM_DATA)['values']['outputs'][field] = val
            self.assert_refused(plan)

    def test_no_op_data_metadata_must_match_its_descriptor(self):
        for address in (PLATFORM_DATA, ALB_DATA, SG_DATA, INVENTORY_DATA, RULE_DATA):
            for key, val in (('mode', 'managed'), ('type', 'aws_iam_role'), ('provider_name', 'other'),
                             ('module_address', 'module.other'), ('deposed', '12345678'), ('previous_address', 'other')):
                with self.subTest(address=address, key=key):
                    plan = plan_fixture()
                    changed = data_change(plan, address)
                    changed[key] = val
                    plan['resource_changes'].append(changed)
                    self.assert_refused(plan)
        plan = plan_fixture()
        plan['prior_state']['values']['root_module']['child_modules'][0]['address'] = 'module.other'
        self.assert_refused(plan)

    def test_native_permission_inventory_and_records_bind_exact_owner_and_group(self):
        for field, val in (('id', 'sgr-00000000000000999'), ('security_group_rule_id', 'sgr-00000000000000999'),
                           ('arn', f'arn:aws:ec2:{REGION}:222222222222:security-group-rule/{PUBLIC_RULE}'),
                           ('security_group_id', BACKEND), ('region', 'us-west-2')):
            plan = plan_fixture()
            get_data(plan, RULE_DATA)['values'][field] = val
            self.assert_refused(plan)
        for field, val in (('ids', [PUBLIC_RULE, PUBLIC_RULE]), ('ids', ['sgr-00000000000000999']),
                           ('ids', [None]), ('filter', [{'name': 'group-id', 'values': [BACKEND]}]),
                           ('filter', []), ('region', 'us-west-2')):
            plan = plan_fixture()
            get_data(plan, INVENTORY_DATA)['values'][field] = val
            self.assert_refused(plan)
        plan = plan_fixture()
        get_change(plan, RETIRED)['change']['before']['security_group_rule_id'] = PUBLIC_RULE
        self.assert_refused(plan)

    def test_native_retirement_record_must_agree_with_managed_source_tuple(self):
        plan = plan_fixture()
        native_id = get_change(plan, RETIRED)['change']['before']['security_group_rule_id']
        native = copy.deepcopy(get_data(plan, RULE_DATA))
        native['address'] = PREFIX + f'data.aws_vpc_security_group_rule.edge_frontend["{native_id}"]'
        native['values'].update(id=native_id, security_group_rule_id=native_id,
                                arn=f'arn:aws:ec2:{REGION}:{ACCOUNT}:security-group-rule/{native_id}',
                                cidr_ipv4=None, referenced_security_group_id=VPC_LINK)
        get_data(plan, INVENTORY_DATA)['values']['ids'].append(native_id)
        plan['prior_state']['values']['root_module']['child_modules'][0]['resources'].append(native)
        self.assert_allowed(plan)
        for key, val in (('is_egress', True), ('ip_protocol', 'udp'), ('from_port', 443), ('to_port', 443),
                         ('referenced_security_group_id', BACKEND), ('cidr_ipv4', '10.0.0.0/8'),
                         ('cidr_ipv6', '::/0'), ('prefix_list_id', 'pl-12345678')):
            with self.subTest(key=key):
                bad = copy.deepcopy(plan)
                get_data(bad, native['address'])['values'][key] = val
                self.assert_refused(bad)

    def test_account_region_alb_group_list_must_match(self):
        for field, val in (('environment', 'other'), ('aws_region', 'us-west-2'), ('internal_alb_arn', ALB + 'bad'),
                           ('alb_security_group_ids', []), ('alb_security_group_ids', [FRONTEND, FRONTEND]),
                           ('alb_security_group_ids', [BACKEND, FRONTEND]),
                           ('alb_security_group_ids', ['not-an-sg', BACKEND])):
            with self.subTest(field=field, val=val):
                plan = plan_fixture()
                plan['variables'][field]['value'] = val
                self.assert_refused(plan)
        self.assertIn(RETIRED, policy.evaluate(plan_fixture(), 'gateway', '222222222222')['protected'])

    def test_private_application_alb_and_all_ownership_fields_required(self):
        for address, field, val in (
                (ALB_DATA, 'arn', ALB + '0'), (ALB_DATA, 'internal', False),
                (ALB_DATA, 'load_balancer_type', 'network'), (ALB_DATA, 'vpc_id', 'vpc-00000000000000009'),
                (ALB_DATA, 'security_groups', [FRONTEND]), (ALB_DATA, 'tags', {}),
                (SG_DATA, 'arn', f'arn:aws:ec2:{REGION}:222222222222:security-group/{FRONTEND}'),
                (SG_DATA, 'vpc_id', 'vpc-00000000000000009'),
                (SG_DATA, 'arn', 'other'), (SG_DATA, 'id', BACKEND), (SG_DATA, 'tags', {})):
            with self.subTest(address=address, field=field):
                plan = plan_fixture()
                get_data(plan, address)['values'][field] = val
                self.assert_refused(plan)
        for address in (ALB_DATA, SG_DATA):
            for key in OWNER_TAGS:
                plan = plan_fixture()
                get_data(plan, address)['values']['tags'][key] = 'other'
                self.assert_refused(plan)

    def test_backend_or_multiple_frontend_owners_cannot_be_deleted(self):
        for group, owner in ((FRONTEND, 'ManagedBackendSecurityGroup'), (BACKEND, 'ManagedLBSecurityGroup')):
            plan = plan_fixture()
            get_data(plan, PREFIX + f'data.aws_security_group.edge_ingress["{group}"]')['values']['tags'][
                'ingress.eks.amazonaws.com/resource'] = owner
            self.assert_refused(plan)

    def test_permission_already_present_must_be_exact_tcp80_ipv4(self):
        for field, val in (('ip_protocol', '-1'), ('ip_protocol', 'udp'), ('from_port', 79), ('to_port', 81),
                           ('cidr_ipv4', None), ('cidr_ipv4', '10.0.0.0/8'), ('cidr_ipv6', '::/0'),
                           ('is_egress', True), ('prefix_list_id', 'pl-12345678'),
                           ('referenced_security_group_id', VPC_LINK)):
            with self.subTest(field=field, val=val):
                plan = plan_fixture()
                get_data(plan, RULE_DATA)['values'][field] = val
                self.assert_refused(plan)
        plan = plan_fixture()
        get_data(plan, INVENTORY_DATA)['values']['ids'] = []
        self.assert_refused(plan)

    def test_retired_rule_tuple_and_both_native_ids_are_exact(self):
        for key, val in (('type', 'egress'), ('protocol', '-1'), ('from_port', 79), ('to_port', 81),
                         ('source_security_group_id', BACKEND), ('security_group_id', BACKEND), ('self', True),
                         ('cidr_blocks', ['0.0.0.0/0']), ('ipv6_cidr_blocks', ['::/0']), ('prefix_list_ids', ['pl-12345678']),
                         ('id', ''), ('security_group_rule_id', None), ('region', 'us-west-2')):
            with self.subTest(key=key):
                plan = plan_fixture()
                get_change(plan, RETIRED)['change']['before'][key] = val
                self.assert_refused(plan)

    def test_exact_managed_move_delete_only(self):
        for key, val in (('previous_address', None), ('previous_address', EDGE + '[1]'),
                         ('module_address', 'module.other'), ('provider_name', 'other'),
                         ('mode', 'data'), ('type', 'other'), ('deposed', '12345678')):
            plan = plan_fixture()
            get_change(plan, RETIRED)[key] = val
            result = policy.evaluate(plan, 'gateway', ACCOUNT)
            self.assertIn(RETIRED, result['blocked'])
        for actions in (['delete', 'create'], ['create', 'delete'], ['forget']):
            plan = plan_fixture()
            get_change(plan, RETIRED)['change']['actions'] = actions
            self.assert_refused(plan)
        for key, val in (('after', {}), ('after_unknown', {'id': True})):
            plan = plan_fixture()
            get_change(plan, RETIRED)['change'][key] = val
            self.assert_refused(plan)

    def test_missing_duplicate_rekeyed_or_replaced_retained_rule_refuses_retirement(self):
        for mutation in ('missing', 'duplicate', 'rekey', 'previous', 'delete', 'update', 'replace', 'id', 'native_id', 'unknown'):
            with self.subTest(mutation=mutation):
                plan = plan_fixture()
                item = get_change(plan, RETAINED)
                if mutation == 'missing':
                    plan['resource_changes'].remove(item)
                elif mutation == 'duplicate':
                    plan['resource_changes'].append(copy.deepcopy(item))
                elif mutation == 'rekey':
                    item['address'] = EDGE + '["2"]'
                elif mutation == 'previous':
                    item['previous_address'] = EDGE + '[0]'
                elif mutation in ('delete', 'update', 'replace'):
                    item['change']['actions'] = ['delete', 'create'] if mutation == 'replace' else [mutation]
                elif mutation == 'unknown':
                    item['change']['after_unknown'] = {'security_group_rule_id': True}
                else:
                    item['change']['after']['id' if mutation == 'id' else 'security_group_rule_id'] += '9'
                self.assert_refused(plan)

    def test_original_source_sg_cannot_change(self):
        for mutation in ('missing', 'duplicate', 'update', 'owner_id', 'vpc_id', 'id', 'arn'):
            plan = plan_fixture()
            item = get_change(plan, SOURCE)
            if mutation == 'missing':
                plan['resource_changes'].remove(item)
            elif mutation == 'duplicate':
                plan['resource_changes'].append(copy.deepcopy(item))
            elif mutation == 'update':
                item['change']['actions'] = ['update']
            else:
                for side in ('before', 'after'):
                    item['change'][side][mutation] = 'other'
            self.assert_refused(plan)

    def test_retained_native_ids_region_and_metadata_cannot_be_spoofed(self):
        for address in (SOURCE, RETAINED):
            for field, val in (('module_address', 'module.other'), ('provider_name', 'other'), ('type', 'aws_iam_role')):
                plan = plan_fixture()
                get_change(plan, address)[field] = val
                self.assert_refused(plan)
            plan = plan_fixture()
            for side in ('before', 'after'):
                get_change(plan, address)['change'][side]['region'] = 'us-west-2'
            self.assert_refused(plan)
        for native_id in ('invalid', 'sgr-00000000000000101', 'sgr-00000000000000104', PUBLIC_RULE):
            plan = plan_fixture()
            for side in ('before', 'after'):
                get_change(plan, RETAINED)['change'][side]['security_group_rule_id'] = native_id
            self.assert_refused(plan)

    def test_adjacent_creation_update_deletion_replacement_and_drift_are_refused(self):
        for kind in ('aws_security_group', 'aws_security_group_rule', 'aws_vpc_security_group_ingress_rule'):
            for actions in (('create',), ('update',), ('delete',), ('delete', 'create')):
                for address in (PREFIX + kind + '.adjacent', 'module.other.' + kind + '.same_group'):
                    with self.subTest(kind=kind, actions=actions, address=address):
                        plan = plan_fixture()
                        plan['resource_changes'].append(change(address, kind, {'security_group_id': FRONTEND}, actions))
                        self.assert_refused(plan)
        plan = plan_fixture()
        drift = copy.deepcopy(get_change(plan, RETAINED))
        drift['change']['before']['security_group_rule_id'] = 'sgr-00000000000000999'
        drift['change']['actions'] = ['update']
        plan['resource_drift'].append(drift)
        self.assert_refused(plan)

    def test_unrelated_routine_api_deployment_replacement_still_allowed(self):
        plan = plan_fixture()
        address = PREFIX + 'aws_api_gateway_deployment.main'
        plan['resource_changes'].append(change(address, 'aws_api_gateway_deployment',
                                               {'rest_api_id': 'example-api'}, ('create', 'delete')))
        result = policy.evaluate(plan, 'gateway', ACCOUNT)
        self.assertEqual(result, {'routine': [RETIRED, address], 'blocked': [], 'protected': []})

    def test_cli_refuses_ownership_mismatch_before_any_destructive_override(self):
        plan = plan_fixture()
        get_data(plan, SG_DATA)['values']['arn'] = f'arn:aws:ec2:{REGION}:222222222222:security-group/{FRONTEND}'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'plan.json'
            path.write_text(json.dumps(plan))
            result = subprocess.run([sys.executable, str(SCRIPT), str(path), 'gateway', ACCOUNT],
                                    capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('protected infrastructure', result.stderr)
        self.assertIn(RETIRED, result.stderr)


if __name__ == '__main__':
    unittest.main()
