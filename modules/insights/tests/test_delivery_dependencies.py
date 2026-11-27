"""Provider deployment observations retain repository authorization in story reads."""
from modules.insights.worker.story_trace import dependency_identities
from modules.insights.worker.story_trace import source_grants
from threading import Barrier
from modules.insights.emitter.registry_runtime import GatewayAuthority


def test_provider_deployment_authorizes_exact_repository():
    for provider in ('github', 'gitlab'):
        record = dict(tenant_id='tenant', project_id='project', source_connection_id='connection',
                      record_type='deployment_attempt', record_id='17/attempt', source_system='deployment',
                      source_scope='42', source_document=dict(native_kind=provider, source_native_id='42'))
        identity, = dependency_identities([record])
        assert identity['record_type'] == 'repository'
        assert identity['record_id'] == '42'
        assert identity['source_connection_id'] == 'connection'


def test_mismatched_or_absent_repository_does_not_gain_repository_authority():
    for scope in ('other', None, '43'):
        record = dict(tenant_id='tenant', project_id='project', source_connection_id='connection',
                      record_type='deployment_attempt', record_id='17/attempt', source_system='deployment',
                      source_scope=scope, source_document=dict(native_kind='github', source_native_id='42'))
        identity, = dependency_identities([record])
        assert identity['record_type'] == 'deployment_attempt'
        assert identity['record_id'] == '17/attempt'


def test_independent_grants_overlap_and_revocation_is_rechecked():
    barrier = Barrier(2)
    class Authority:
        revoked = False
        def grant(self, token, actor, tenant, project, product, source):
            barrier.wait(timeout=2)
            return not (self.revoked and source == 'second')
    authority = Authority()
    assert source_grants(authority, 'token', {}, 'tenant', 'project', 'product', ['first', 'second'])
    authority.revoked = True
    assert not source_grants(authority, 'token', {}, 'tenant', 'project', 'product', ['first', 'second'])


def test_repository_grants_share_scope_reads_but_never_cache_a_revoked_binding():
    authority = GatewayAuthority('https://gateway.example')
    calls = []
    barrier = Barrier(2)
    revoked = False
    def get(path, token):
        calls.append(path)
        barrier.wait(timeout=2)
        if path.endswith('/bindings'):
            return {'items': [{'status': 'healthy', 'selection': {'connection_ref': {'id': 'first'}}},
                              {'status': 'revoked' if revoked else 'healthy', 'selection': {'connection_ref': {'id': 'second'}}}]}
        return {'tenant_id': 'tenant', 'project_id': 'project'}
    authority.get = get
    assert authority.grants('token', {'org_id': 'tenant'}, 'tenant', 'project', 'product', ['first', 'second'])
    assert len(calls) == 2
    revoked = True
    assert not authority.grants('token', {'org_id': 'tenant'}, 'tenant', 'project', 'product', ['first', 'second'])
    assert len(calls) == 4
