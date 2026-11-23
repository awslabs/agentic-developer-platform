"""Internal-plane retirement must retain shared backend access and exact ownership."""
import copy
import json
import unittest

from test_upgrade_auto_mode_sg import (
    ACCOUNT, ALB, ALB_DATA, BACKEND, CLUSTER, EDGE, FRONTEND, INVENTORY_DATA,
    OWNER_TAGS, PREFIX, PROVIDER, REGION, RETAINED, RETIRED, RULE_DATA, SG_DATA,
    VPC, VPC_LINK, change, data_change, get_change, get_data, plan_fixture, policy,
    resource, rule,
)

INTERNAL = PREFIX + 'aws_security_group_rule.internal_plane_alb_from_vpc_link'
INTERNAL_RETIRED = INTERNAL + '["0"]'
INTERNAL_RETAINED = INTERNAL + '["1"]'
SHARED = 'sg-00000000000000004'
SHARED_RULE = EDGE + '["0"]'
INTERNAL_ALB = ALB.replace('/example/', '/internal-example/')


def internal_address(address):
    return address.replace('edge_ingress', 'internal_ingress').replace('edge_frontend', 'internal_frontend')


def internal_fixture(shared=True):
    plan = plan_fixture()
    plan['resource_changes'] = [item for item in plan['resource_changes']
                                if not item['address'].startswith(INTERNAL)]
    # Reuse the exact edge proof fixtures with the separate internal bindings.
    plan = json.loads(json.dumps(plan).replace(EDGE, INTERNAL)
                      .replace('edge_ingress', 'internal_ingress').replace('edge_frontend', 'internal_frontend')
                      .replace('adp-gateway/bedrockgateway', 'adp-gateway/bedrockgateway-internal'))
    plan['variables']['internal_plane_alb_arn'] = {'value': INTERNAL_ALB}
    plan['variables']['internal_plane_alb_security_group_ids'] = plan['variables'].pop('alb_security_group_ids')
    plan['variables']['alb_security_group_ids'] = {'value': [SHARED] if shared else []}
    get_data(plan, internal_address(ALB_DATA))['values']['arn'] = INTERNAL_ALB
    if shared:
        attachments = [SHARED, FRONTEND, BACKEND]
        plan['variables']['internal_plane_alb_security_group_ids']['value'] = attachments
        get_data(plan, internal_address(ALB_DATA))['values']['security_groups'] = attachments
        records = plan['prior_state']['values']['root_module']['child_modules'][0]['resources']
        records.append(resource(ALB_DATA, 'aws_lb', {
            'arn': ALB, 'internal': True, 'load_balancer_type': 'application', 'vpc_id': VPC,
            'security_groups': [SHARED], 'tags': OWNER_TAGS, 'region': REGION}, 'data'))
        records.append(resource(PREFIX + f'data.aws_security_group.internal_ingress["{SHARED}"]',
                                'aws_security_group', {
            'id': SHARED, 'arn': f'arn:aws:ec2:{REGION}:{ACCOUNT}:security-group/{SHARED}',
            'vpc_id': VPC, 'region': REGION,
            'tags': {'ingress.eks.amazonaws.com/resource': 'ManagedBackendSecurityGroup'}}, 'data'))
        plan['resource_changes'].append(change(SHARED_RULE, 'aws_security_group_rule', rule(SHARED, '104')))
    return plan


class InternalAutoModeRetirementTests(unittest.TestCase):
    def assert_allowed(self, plan, module='gateway'):
        before = copy.deepcopy(plan)
        self.assertEqual(policy.evaluate(plan, module, ACCOUNT),
                         {'routine': [INTERNAL_RETIRED], 'blocked': [], 'protected': []})
        self.assertEqual(plan, before)

    def assert_refused(self, plan):
        result = policy.evaluate(plan, 'gateway', ACCOUNT)
        self.assertIn(INTERNAL_RETIRED, result['blocked'])
        self.assertIn(INTERNAL_RETIRED, result['protected'])

    def test_internal_retirement_preserves_unique_indexes_and_shared_edge_rule(self):
        for shared in (False, True):
            for module in ('gateway', 'gateway-alb-wire', 'gateway-final'):
                with self.subTest(shared=shared, module=module):
                    self.assert_allowed(internal_fixture(shared), module)

    def test_internal_retirement_requires_internal_not_edge_ownership(self):
        for address in (internal_address(ALB_DATA), internal_address(SG_DATA)):
            for key, value in (('eks:eks-cluster-name', 'other-cluster'),
                               ('ingress.eks.amazonaws.com/stack', OWNER_TAGS['ingress.eks.amazonaws.com/stack'])):
                plan = internal_fixture()
                get_data(plan, address)['values']['tags'][key] = value
                self.assert_refused(plan)
        for owner in ('ManagedBackendSecurityGroup', 'customer-owned', ''):
            plan = internal_fixture()
            get_data(plan, internal_address(SG_DATA))['values']['tags']['ingress.eks.amazonaws.com/resource'] = owner
            self.assert_refused(plan)

    def test_full_attachment_and_shared_edge_binding_are_required(self):
        for field, value in (
                ('internal_plane_alb_arn', ALB),
                ('internal_plane_alb_security_group_ids', [FRONTEND, BACKEND]),
                ('internal_plane_alb_security_group_ids', [SHARED, BACKEND, FRONTEND]),
                ('internal_plane_alb_security_group_ids', [SHARED, FRONTEND, FRONTEND]),
                ('alb_security_group_ids', []), ('alb_security_group_ids', [SHARED, FRONTEND]),
                ('alb_security_group_ids', [SHARED, SHARED]), ('alb_security_group_ids', None)):
            with self.subTest(field=field, value=value):
                plan = internal_fixture()
                plan['variables'][field]['value'] = value
                self.assert_refused(plan)
        for address in (internal_address(ALB_DATA), ALB_DATA):
            for field, value in (('arn', 'other'), ('internal', False), ('load_balancer_type', 'network'),
                                 ('vpc_id', 'vpc-99999999999999999'), ('security_groups', [FRONTEND])):
                plan = internal_fixture()
                get_data(plan, address)['values'][field] = value
                self.assert_refused(plan)

    def test_each_owner_and_permission_read_must_be_known_and_unambiguous(self):
        addresses = [internal_address(address) for address in (ALB_DATA, SG_DATA, INVENTORY_DATA, RULE_DATA)]
        addresses += [ALB_DATA, PREFIX + f'data.aws_security_group.internal_ingress["{SHARED}"]']
        for address in addresses:
            for mutation in ('absent', 'unknown', 'pending', 'duplicate', 'different_views'):
                with self.subTest(address=address, mutation=mutation):
                    plan = internal_fixture()
                    item = get_data(plan, address)
                    if mutation == 'absent':
                        item['address'] += '.missing'
                    elif mutation == 'duplicate':
                        plan['prior_state']['values']['root_module']['child_modules'][0]['resources'].append(copy.deepcopy(item))
                    elif mutation == 'different_views':
                        plan['planned_values'] = copy.deepcopy(plan['prior_state']['values'])
                        item['values']['id'] = 'changed'
                    else:
                        record = data_change(plan, address)
                        record['change']['actions'] = ['read'] if mutation == 'pending' else ['no-op']
                        record['change']['after_unknown'] = {'id': True} if mutation == 'unknown' else {}
                        plan['resource_changes'].append(record)
                    self.assert_refused(plan)

    def test_controller_permission_must_remain_exact(self):
        for field, value in (('ip_protocol', 'udp'), ('from_port', 0), ('to_port', 65535),
                             ('cidr_ipv4', '10.0.0.0/8'), ('is_egress', True),
                             ('security_group_id', SHARED), ('referenced_security_group_id', VPC_LINK)):
            plan = internal_fixture()
            get_data(plan, internal_address(RULE_DATA))['values'][field] = value
            self.assert_refused(plan)
        plan = internal_fixture()
        get_data(plan, internal_address(INVENTORY_DATA))['values']['ids'] = []
        self.assert_refused(plan)

    def test_still_present_redundant_native_rule_must_match_source_tuple(self):
        plan = internal_fixture()
        native_id = get_change(plan, INTERNAL_RETIRED)['change']['before']['security_group_rule_id']
        native = copy.deepcopy(get_data(plan, internal_address(RULE_DATA)))
        native['address'] = PREFIX + f'data.aws_vpc_security_group_rule.internal_frontend["{native_id}"]'
        native['values'].update(id=native_id, security_group_rule_id=native_id,
                                arn=f'arn:aws:ec2:{REGION}:{ACCOUNT}:security-group-rule/{native_id}',
                                cidr_ipv4=None, referenced_security_group_id=VPC_LINK)
        get_data(plan, internal_address(INVENTORY_DATA))['values']['ids'].append(native_id)
        plan['prior_state']['values']['root_module']['child_modules'][0]['resources'].append(native)
        self.assert_allowed(plan)
        native['values']['referenced_security_group_id'] = SHARED
        self.assert_refused(plan)

    def test_shared_or_unique_backend_rule_cannot_disappear_or_change(self):
        for address in (INTERNAL_RETAINED, SHARED_RULE):
            for mutation in ('absent', 'duplicate', 'rekey', 'unknown', 'update', 'delete', 'drift', 'native_id'):
                with self.subTest(address=address, mutation=mutation):
                    plan = internal_fixture()
                    item = get_change(plan, address)
                    if mutation == 'absent':
                        plan['resource_changes'].remove(item)
                    elif mutation == 'duplicate':
                        plan['resource_changes'].append(copy.deepcopy(item))
                    elif mutation == 'rekey':
                        item['address'] = address.replace('["1"]', '["2"]').replace('["0"]', '["2"]')
                    elif mutation == 'unknown':
                        item['change']['after_unknown'] = {'security_group_rule_id': True}
                    elif mutation == 'drift':
                        drift = copy.deepcopy(item)
                        drift['change']['actions'] = ['update']
                        drift['change']['before']['security_group_rule_id'] += '0'
                        plan['resource_drift'].append(drift)
                    elif mutation == 'native_id':
                        item['change']['after']['security_group_rule_id'] += '0'
                    else:
                        item['change']['actions'] = [mutation]
                    self.assert_refused(plan)

    def test_retirement_cannot_use_full_attachment_index_or_replace(self):
        for field, value in (('previous_address', INTERNAL + '[1]'), ('previous_address', None),
                             ('provider_name', 'other'), ('module_address', 'module.other')):
            plan = internal_fixture()
            get_change(plan, INTERNAL_RETIRED)[field] = value
            self.assert_refused(plan)
        for actions in (['delete', 'create'], ['create', 'delete']):
            plan = internal_fixture()
            get_change(plan, INTERNAL_RETIRED)['change']['actions'] = actions
            self.assert_refused(plan)


if __name__ == '__main__':
    unittest.main()
