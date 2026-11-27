"""Verify retained parser qualification against the selected release and live isolation.

The operator supplies the digest of a real qualification receipt through the
protected release workflow. This module never creates evidence or parser Jobs.
"""
import hashlib
import json
import re
import time


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verify(release, qualification, read, *, now=None):
    def require(condition, message):
        if not condition:
            raise ValueError('Parser qualification: ' + message)

    require(isinstance(qualification, dict), 'a real runtime receipt is required')
    q = qualification
    require(q.get('schema_version') == 'product-parser-qualification/v1' and q.get('status') == 'qualified', 'runtime did not qualify')
    require(not q.get('cleanup_errors') and q.get('product_indexing') is False and q.get('engine_activation') is False, 'qualification scope differs')
    image = q.get('image', '')
    ingestion = release['components']['ingestion']
    require(isinstance(image, str) and image.startswith(ingestion['image'].split('@')[0] + '@')
            and re.fullmatch(r'.+@sha256:[0-9a-f]{64}', image), 'exact deployment parser digest is required')
    require(q.get('source_revision') == ingestion['source_revision'], 'parser and ingestion source revisions differ')
    timestamp = q.get('finished_at')
    now = time.time() if now is None else now
    require(type(timestamp) in (int, float) and 0 <= now - timestamp <= 86400, 'runtime evidence is expired or in the future')
    cluster = q.get('cluster_arn')
    require(isinstance(cluster, str) and re.fullmatch(r'arn:aws:eks:[a-z0-9-]+:[0-9]{12}:cluster/[A-Za-z0-9_-]+', cluster), 'invalid cluster binding')
    require(read(['kubectl', 'config', 'current-context']).strip() == cluster, 'Kubernetes context differs')
    require(image.split('.', 1)[0] == cluster.split(':')[4], 'parser registry is outside the target account')
    tests = q.get('tests')
    require(isinstance(tests, list) and len(tests) == 3 and all(isinstance(test, dict) for test in tests), 'missing runtime tests')
    require({test.get('language') for test in tests} == {'python', 'typescript', 'timeout'}, 'missing or duplicated runtime tests')
    require(len({test.get('job_uid') for test in tests}) == 3
            and all(isinstance(test.get('job_uid'), str) and test['job_uid'] and test.get('deletion_observed') is True for test in tests),
            'original Job deletion was not observed')
    timeout = next(test for test in tests if test['language'] == 'timeout')
    require(timeout.get('deadline_enforced') is True, 'hard deadline was not demonstrated')

    namespace = 'agent-context-parser'
    policies = json.loads(read(['kubectl', 'get', 'networkpolicies', '-n', namespace, '-o', 'json']))
    require(isinstance(policies.get('items'), list) and len(policies['items']) == 1, 'unexpected parser network policies')
    policy = policies['items'][0]
    require(policy['metadata']['name'] == 'deny-all', 'deny-all policy is absent')
    require(policy['spec'].get('podSelector') == {} and set(policy['spec'].get('policyTypes', [])) == {'Ingress', 'Egress'}
            and not policy['spec'].get('ingress') and not policy['spec'].get('egress'), 'network isolation changed')
    for test in tests:
        if test['language'] == 'timeout':
            continue
        require((test.get('records'), test.get('calls')) == ({'python': (17, 4), 'typescript': (28, 6)}[test['language']]),
                'source fixture results differ')
        require(isinstance(test.get('output_sha256'), str) and re.fullmatch(r'[0-9a-f]{64}', test['output_sha256']), 'missing output digest')
        probe = test.get('isolation', {})
        require(isinstance(probe, dict), 'missing process isolation evidence')
        require(type(probe.get('uid')) is int and probe['uid'] == 1001
                and type(probe.get('capabilities')) is int and probe['capabilities'] == 0
                and probe.get('no_new_privileges') is True and probe.get('root_read_only') is True
                and probe.get('credentials_absent') is True and type(probe.get('pids_limit')) is int and probe['pids_limit'] == 128,
                'process isolation was not demonstrated')
        network = probe.get('network')
        require(isinstance(network, list) and len(network) == 3
                and all(isinstance(target, dict) and target.get('blocked') is True for target in network), 'network denial was not demonstrated')
        api = json.loads(read(['kubectl', 'get', 'service', 'kubernetes', '-n', 'default', '-o', 'json']))
        require({(target.get('host'), target.get('port')) for target in network}
                == {(api['spec']['clusterIP'], 443), ('169.254.169.254', 80), ('1.1.1.1', 443)}, 'network probes differ')
        require(probe.get('policy_uid') == policy['metadata']['uid'] and probe.get('policy_spec_sha256') == digest(policy['spec']), 'network policy changed')
        pool_name = probe.get('nodepool_name')
        require(isinstance(pool_name, str) and re.fullmatch(r'adp-[a-z0-9-]+-agent-context-parser', pool_name), 'invalid parser capacity')
        pool = json.loads(read(['kubectl', 'get', 'nodepool', pool_name, '-o', 'json']))
        nodeclass_name = pool['spec']['template']['spec']['nodeClassRef']['name']
        nodeclass = json.loads(read(['kubectl', 'get', 'nodeclass', nodeclass_name, '-o', 'json']))
        require(nodeclass['metadata']['uid'] == probe.get('nodeclass_uid') and digest(nodeclass['spec']) == probe.get('nodeclass_spec_sha256')
                and pool['metadata']['uid'] == probe.get('nodepool_uid') and digest(pool['spec']) == probe.get('nodepool_spec_sha256'),
                'parser capacity changed after qualification')
        require(nodeclass['spec'].get('networkPolicy') == 'DefaultDeny'
                and nodeclass['spec'].get('advancedCompute', {}).get('kubelet', {}).get('podPidsLimit') == 128
                and pool['spec']['template']['metadata']['labels'].get('adp.io/product-parser') == 'isolated-v1',
                'startup isolation differs')
    return image
