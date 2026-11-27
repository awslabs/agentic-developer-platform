"""Canonical App state repair retains current containers and refuses uncertain ownership."""
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

from botocore.exceptions import ClientError
import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location('app_reconciliation', SCRIPTS / 'reconcile-github-app-secrets.py')
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)
ACCOUNT = '123456789012'


def missing(code='ResourceNotFoundException'):
    return ClientError({'Error': {'Code': code}}, 'MetadataRead')


def secret(suffix, version='New001'):
    name = f'adp/dev/github-app/adp-agent-platform-{suffix}'
    return {'Name': name, 'ARN': f'arn:aws:secretsmanager:us-east-1:{ACCOUNT}:secret:{name}-{version}',
            'VersionIdsToStages': {'version-1': ['AWSCURRENT']},
            'Tags': [{'Key': 'ManagedBy', 'Value': 'adp-gateway-register'}, {'Key': 'AppSlug', 'Value': 'example-app'}]}


def resource(suffix, arn):
    return {'mode': 'managed', 'type': 'aws_secretsmanager_secret', 'name': 'github_app_' + ('id' if suffix == 'id' else 'key'),
            'instances': [{'attributes': {'name': secret(suffix)['Name'], 'arn': arn, 'id': arn}}]}


@pytest.fixture
def target(tmp_path, monkeypatch):
    data = {'state': {'version': 4, 'lineage': 'original', 'serial': 7, 'resources': [
        resource(s, secret(s, 'Old001')['ARN']) for s in ('id', 'key')] + [
        {'mode': 'managed', 'type': 'aws_s3_bucket', 'name': 'audit', 'instances': [{'attributes': {'id': 'retained-audit'}}]}]},
        'secrets': {secret(s)['Name']: secret(s) for s in ('id', 'key')}, 'calls': [], 'metadata_reads': [],
        'account': ACCOUNT, 'fail_import': False, 'client_regions': {}}
    backend = tmp_path / 'tfdata'
    backend.mkdir()
    (backend / 'terraform.tfstate').write_text(json.dumps({'backend': {'type': 's3', 'config': {
        'bucket': f'adp-terraform-state-{ACCOUNT}', 'key': 'dev/modules/webhook-ingress/terraform.tfstate', 'region': 'us-east-1'}}}))
    monkeypatch.setenv('TF_DATA_DIR', str(backend))

    def describe_secret(*, SecretId):
        data['metadata_reads'].append(SecretId)
        if data.get('denied'):
            raise missing('AccessDeniedException')
        found = data['secrets'].get(SecretId) or next((v for v in data['secrets'].values() if v['ARN'] == SecretId), None)
        if not found:
            raise missing()
        return copy.deepcopy(found)

    def head_object(**kwargs):
        if data['state'] is None:
            raise missing('404')
        return {}

    clients = {'sts': SimpleNamespace(get_caller_identity=lambda: {'Account': data['account']}),
               'secretsmanager': SimpleNamespace(describe_secret=describe_secret),
               's3': SimpleNamespace(head_object=head_object)}
    def client(name, **kwargs):
        data['client_regions'][name] = kwargs['region_name']
        return clients[name]
    monkeypatch.setattr(app.boto3, 'client', client)

    def command(args, directory):
        data['calls'].append(args)
        if args[0] == 'git':
            return 'a' * 40
        if args[1:3] == ['workspace', 'show']:
            return 'default'
        if args[1:3] == ['state', 'pull']:
            return json.dumps(data['state'])
        if args[1:3] == ['state', 'rm']:
            assert args[3] == '-lock-timeout=60s'
            data['state']['resources'] = [r for r in data['state']['resources'] if r['type'] + '.' + r['name'] != args[-1]]
            data['state']['serial'] += 1
            if data.get('change_after_remove'):
                data['secrets'][secret('id')['Name']]['VersionIdsToStages'] = {'concurrent-version': ['AWSCURRENT']}
            return ''
        if args[1] == 'import':
            assert args[2:4] == ['-input=false', '-lock-timeout=60s']
            if data['fail_import']:
                raise RuntimeError('simulated import failure')
            address, arn = args[-2:]
            suffix = app.ADDRESSES[address]
            if data['state'] is None:
                data['state'] = {'version': 4, 'lineage': 'new-original', 'serial': 0, 'resources': []}
            data['state']['resources'].append(resource(suffix, arn))
            data['state']['serial'] += 1
            if data.get('fail_after_import'):
                data['fail_after_import'] = False
                raise RuntimeError('uncertain import response')
            return ''
        pytest.fail('Unexpected command: ' + repr(args))

    monkeypatch.setattr(app, 'command', command)
    return SimpleNamespace(data=data, evidence=tmp_path / 'evidence', backend=backend,
                           run=lambda variables=None: app.reconcile(ACCOUNT, 'us-east-1', 'dev', tmp_path / 'evidence', variables or []))


def mutations(target):
    return [c for c in target.data['calls'] if c[1:3] == ['state', 'rm'] or c[1] == 'import']


def test_positive_absence_rebinds_only_two_stale_addresses_with_private_backups(target):
    audit = copy.deepcopy(target.data['state']['resources'][-1])
    receipt = target.run(['-var-file=defaults.tfvars', '-var', 'agent_image=registry@sha256:digest'])
    assert receipt['status'] == 'verified'
    assert receipt['secret_values_read'] is receipt['aws_mutations'] is False
    assert receipt['retained_metadata_before'] == receipt['retained_metadata_after']
    assert [c[1] for c in mutations(target)] == ['state', 'import', 'state', 'import']
    assert target.data['state']['lineage'] == 'original'
    assert audit in target.data['state']['resources']
    for entry in receipt['operations']:
        assert entry['status'] == 'imported_verified'
        assert Path(entry['backup']).stat().st_mode & 0o077 == 0
        assert Path(entry['backup']).read_text()
        assert entry['current_metadata']['VersionIdsToStages'] == {'version-1': ['AWSCURRENT']}
    for call in mutations(target):
        assert '-lock=false' not in call
        if call[1] == 'import':
            assert len(call) == 8 and call[4].startswith('-config=') and call[5].startswith('-var-file=')
            config = Path(call[4].removeprefix('-config='))
            assert config.is_absolute() and config.stat().st_mode & 0o077 == 0
            path = config / 'main.tf.json'
            assert path.stat().st_mode & 0o077 == 0
            data = json.loads(path.read_text())
            assert data == {
                'terraform': {'backend': {'s3': {}}, 'required_providers': {'aws': {'source': 'hashicorp/aws'}}},
                'provider': {'aws': {'region': 'us-east-1', 'allowed_account_ids': [ACCOUNT]}},
                'resource': {'aws_secretsmanager_secret': {call[-2].split('.')[1]: {'name': secret(app.ADDRESSES[call[-2]])['Name']}}},
            }
            entry = next(entry for entry in receipt['operations'] if entry['address'] == call[-2])
            assert entry['import_config'] == str(path)
            assert entry['import_config_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
            output_vars = Path(call[5].removeprefix('-var-file='))
            assert output_vars.stat().st_mode & 0o077 == 0 and json.loads(output_vars.read_text()) == {}
            assert entry['import_output_vars'] == str(output_vars)
            assert entry['import_output_vars_sha256'] == hashlib.sha256(output_vars.read_bytes()).hexdigest()


def test_partially_imported_state_retains_empty_records_and_lifecycle_metadata(target):
    target.data['state']['resources'][0] = resource('id', secret('id')['ARN'])
    target.data['state']['resources'][-1]['instances'][0]['create_before_destroy'] = True
    target.data['state']['resources'].extend(
        {'mode': 'managed', 'type': 'aws_s3_bucket', 'name': f'disabled_{i}',
         'provider': 'provider["registry.terraform.io/hashicorp/aws"]', 'instances': []}
        for i in range(51))
    before = copy.deepcopy(target.data['state'])
    result = target.run()
    assert result['status'] == 'verified'
    assert [(entry['address'], entry['action']) for entry in result['operations']] == [
        ('aws_secretsmanager_secret.github_app_id', 'unchanged'),
        ('aws_secretsmanager_secret.github_app_key', 'rebind')]
    assert [call[-2] for call in mutations(target) if call[1] == 'import'] == ['aws_secretsmanager_secret.github_app_key']
    app.state_transition(before, target.data['state'], 'aws_secretsmanager_secret.github_app_key')
    assert len([r for r in target.data['state']['resources'] if r['instances'] == []]) == 51
    target.data['calls'].clear()
    assert target.run()['status'] == 'verified'
    assert not mutations(target)


@pytest.mark.parametrize('change', ['attribute', 'attribute-type', 'ordered-attribute', 'lifecycle', 'private',
                                   'schema', 'dependencies', 'sensitivity', 'empty-record', 'remove-resource'])
def test_import_return_is_recorded_but_retained_resource_changes_still_block(target, monkeypatch, change):
    checked_state(target)
    real_command = app.command
    private_value = 'synthetic-private-mutation'

    def changed_import(args, directory):
        result = real_command(args, directory)
        if args[1] != 'import':
            return result
        rows = target.data['state']['resources']
        retained = next(r for r in rows if r['type'] == 'aws_s3_bucket')
        instance = retained['instances'][0]
        if change == 'attribute':
            instance['attributes']['id'] = private_value
        elif change == 'attribute-type':
            instance['attributes']['enabled'] = 1
        elif change == 'ordered-attribute':
            instance['attributes']['ordered_values'].reverse()
        elif change == 'lifecycle':
            instance['create_before_destroy'] = True
        elif change == 'private':
            instance['private'] = private_value
        elif change == 'schema':
            instance['schema_version'] = 1
        elif change == 'dependencies':
            instance['dependencies'] = ['aws_s3_bucket.other']
        elif change == 'sensitivity':
            instance['sensitive_attributes'] = [['id']]
        elif change == 'empty-record':
            rows.append({'mode': 'managed', 'type': 'aws_s3_bucket', 'name': 'empty', 'instances': []})
        elif change == 'remove-resource':
            rows.remove(retained)
        return result

    monkeypatch.setattr(app, 'command', changed_import)
    with pytest.raises(ValueError, match='changed another managed state resource') as error:
        target.run()
    receipt = json.loads(next(target.evidence.glob('reconciliation-*.json')).read_text())
    assert receipt['status'] == 'incomplete'
    assert len(receipt['operations']) == 1
    assert receipt['operations'][0]['status'] == 'import_returned'
    assert len(mutations(target)) == 2
    assert private_value not in json.dumps(receipt) + str(error.value)


@pytest.mark.parametrize('change', ['value', 'type', 'sensitivity', 'remove', 'add'])
def test_import_output_changes_remain_private_and_block_completion(target, monkeypatch, change):
    checked_state(target)
    real_command = app.command
    private_value = 'synthetic-private-output'

    def changed_import(args, directory):
        result = real_command(args, directory)
        if args[1] == 'import':
            outputs = target.data['state']['outputs']
            if change == 'value':
                outputs['guarded']['value'] = private_value
            elif change == 'type':
                outputs['guarded']['type'] = 'number'
            elif change == 'sensitivity':
                outputs['guarded']['sensitive'] = True
            elif change == 'remove':
                outputs.clear()
            elif change == 'add':
                outputs['other'] = {'type': 'string', 'value': private_value}
        return result

    monkeypatch.setattr(app, 'command', changed_import)
    with pytest.raises(ValueError, match='changed original state outputs') as error:
        target.run()
    receipt = json.loads(next(target.evidence.glob('reconciliation-*.json')).read_text())
    assert receipt['status'] == 'incomplete'
    assert receipt['operations'][0]['status'] == 'import_returned'
    assert len(mutations(target)) == 2
    assert private_value not in json.dumps(receipt) + str(error.value)


@pytest.mark.parametrize('output', [
    {'type': 'string', 'value': None},
    {'type': ['object', {'${unsupported}': 'string'}], 'value': {'${unsupported}': 'private'}},
    {'type': ['unknown-type', 'string'], 'value': []},
])
def test_unrepresentable_output_refuses_before_state_mutation(target, output):
    target.data['state']['outputs'] = {'legacy': output}
    with pytest.raises(ValueError):
        target.run()
    assert not mutations(target)
    assert not list(target.evidence.glob('before-*.tfstate'))


def test_exact_decimal_handling_is_confined_to_import_output_values():
    document = '{"outputs":{"exact":{"type":"number","value":0.123456789012345678901}},"resources":[{"value":0.123456789012345678901,"enabled":true}]}'
    state = app.PulledState(document)
    assert app.state_outputs(state)['exact']['value'] == '0.123456789012345678901'
    assert type(state['resources'][0]['value']) is float
    assert type(state['resources'][0]['enabled']) is bool
    assert json.dumps(state, sort_keys=True) == json.dumps(json.loads(document), sort_keys=True)
    app.same_state(state, json.loads(document))


def retained_output_fixture():
    return {
        'literal': {'type': 'string', 'value': '${literal} %{ if false } untouched', 'sensitive': True},
        'number': {'type': 'number', 'value': 123}, 'boolean': {'type': 'bool', 'value': True},
        'decimal': {'type': 'number', 'value': '__EXACT_DECIMAL__'},
        'map': {'type': ['map', 'string'], 'value': {}}, 'object': {'type': ['object', {}], 'value': {}},
        'list': {'type': ['list', 'string'], 'value': []},
        'tuple': {'type': ['tuple', ['string', 'number', 'bool']], 'value': ['text', 2, False]},
        'set': {'type': ['set', 'string'], 'value': ['alpha', 'omega']},
        'nulls': {'type': ['object', {'string': 'string', 'number': 'number', 'path-list': ['list', 'string']}],
                  'value': {'string': None, 'number': None, 'path-list': None}},
    }


@pytest.mark.parametrize('partial', [False, True])
def test_real_terraform_app_only_import_preserves_original_and_partial_state(tmp_path, partial):
    terraform = shutil.which('terraform')
    if not terraform:
        pytest.skip('Terraform is required for the local-only import regression')
    module = tmp_path / 'module'
    module.mkdir()
    cli = tmp_path / 'terraform.rc'
    cli.write_text('')
    # This proof uses only Terraform's built-in provider and a fresh local
    # backend. No inherited cloud credentials, CLI settings or remote state.
    env = {'PATH': str(Path(terraform).parent) + os.pathsep + os.defpath, 'TF_CLI_CONFIG_FILE': str(cli),
           'CHECKPOINT_DISABLE': '1', 'TF_IN_AUTOMATION': '1'}

    def write_config(directory, resources):
        directory.mkdir(exist_ok=True)
        (directory / 'main.tf.json').write_text(json.dumps({
            'terraform': {'backend': {'local': {}}}, 'resource': {'terraform_data': resources}}))

    def run(*args):
        result = subprocess.run([terraform, *args], cwd=module, env=env, text=True, capture_output=True, timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    def state():
        return app.PulledState(run('state', 'pull'))

    def rows(value):
        return {r['name']: r for r in value['resources']}

    write_config(module, {'retained': {}})
    run('init', '-input=false', '-no-color')
    run('import', '-input=false', '-lock-timeout=60s', 'terraform_data.retained', 'synthetic-retained')
    original = state()
    backend_file = module / '.terraform/terraform.tfstate'
    backend_before = backend_file.read_bytes()
    full_resources = {'retained': {}, 'first': {}, 'second': {},
                      'pending': {'input': '${terraform_data.retained.id}', 'lifecycle': {'create_before_destroy': True}}}
    full_resources.update({f'disabled_{i}': {'count': 0} for i in range(51)})
    write_config(module, full_resources)
    run('import', '-input=false', '-lock-timeout=60s', 'terraform_data.first', 'synthetic-first')
    imported = state()
    assert len([r for r in imported['resources'] if r['instances'] == []]) == 51
    assert 'create_before_destroy' not in rows(original)['retained']['instances'][0]
    assert rows(imported)['retained']['instances'][0]['create_before_destroy'] is True
    with pytest.raises(ValueError, match='changed another managed state resource'):
        app.state_transition(original, imported, 'terraform_data.first')

    if not partial:
        # Reset only this synthetic local file to exercise the pre-import shape.
        (module / 'terraform.tfstate').write_text(json.dumps(original))
    initial = state()
    if partial:
        for row in initial['resources']:
            if row['name'].startswith('disabled_') and int(row['name'].removeprefix('disabled_')) >= 45:
                row['module'] = 'module.optional'
    initial['outputs'] = retained_output_fixture()
    (module / 'terraform.tfstate').write_text(json.dumps(initial).replace(
        '"__EXACT_DECIMAL__"', '0.12345678901234567890123456789'))
    prior = state()
    preserved = copy.deepcopy(rows(prior)['retained'])
    preserved_outputs = copy.deepcopy(app.state_outputs(prior))
    imported_names = []
    for name in ('first', 'second'):
        if rows(prior).get(name, {}).get('instances'):
            continue
        address = 'aws_secretsmanager_secret.github_app_' + ('id' if name == 'first' else 'key')
        config, output_vars = app.import_configuration(address, 'synthetic', ACCOUNT, 'us-east-1', tmp_path, prior)
        definition = json.loads(config.read_text())
        # Exercise the production output configuration with only the built-in
        # provider/local backend. Never initialize or invoke a cloud provider.
        definition['terraform'] = {'backend': {'local': {}}}
        definition.pop('provider')
        definition['resource'] = {'terraform_data': {name: {}}}
        config.write_text(json.dumps(definition))
        run('import', '-input=false', '-lock-timeout=60s', '-config=' + str(config.parent),
            '-var-file=' + str(output_vars),
            'terraform_data.' + name, 'synthetic-' + name)
        actual = state()
        app.state_transition(prior, actual, 'terraform_data.' + name)
        assert actual['serial'] == prior['serial'] + 1
        assert backend_file.read_bytes() == backend_before
        assert rows(actual)[name]['instances'][0]['attributes']['id'] == 'synthetic-' + name
        imported_names.append(name)
        prior = actual
    assert imported_names == (['second'] if partial else ['first', 'second'])
    assert rows(prior)['retained'] == preserved
    assert app.state_outputs(prior) == preserved_outputs
    assert len([r for r in prior['resources'] if r['instances'] == []]) == (51 if partial else 0)
    assert len([r for r in prior['resources'] if r.get('module')]) == (6 if partial else 0)
    assert all(rows(prior)[name]['instances'] for name in ('first', 'second'))


def test_failed_import_resumes_without_repeating_remove_or_touching_credentials(target):
    target.data['fail_import'] = True
    with pytest.raises(RuntimeError, match='simulated import failure'):
        target.run()
    assert app.owned(target.data['state'], 'aws_secretsmanager_secret.github_app_id') is None
    assert len(list(target.evidence.glob('before-*.tfstate'))) == 1
    target.data['fail_import'] = False
    target.data['calls'].clear()
    assert target.run()['status'] == 'verified'
    removed = [c[-1] for c in mutations(target) if c[1:3] == ['state', 'rm']]
    assert removed == ['aws_secretsmanager_secret.github_app_key']
    assert all(v['VersionIdsToStages'] == {'version-1': ['AWSCURRENT']} for v in target.data['secrets'].values())


def test_uncertain_successful_import_is_rediscovered_without_replay(target):
    target.data['fail_after_import'] = True
    with pytest.raises(RuntimeError, match='uncertain import response'):
        target.run()
    target.data['calls'].clear()
    assert target.run()['status'] == 'verified'
    assert [c[-2] for c in mutations(target) if c[1] == 'import'] == ['aws_secretsmanager_secret.github_app_key']


def test_state_serial_change_before_transition_refuses_without_removal(target, monkeypatch):
    real_pull = app.pull
    calls = []
    def concurrent_pull(*args):
        calls.append(True)
        if len(calls) == 2:
            target.data['state']['serial'] += 1
        return real_pull(*args)
    monkeypatch.setattr(app, 'pull', concurrent_pull)
    with pytest.raises(ValueError, match='state changed'):
        target.run()
    assert not mutations(target)


def checked_state(target):
    state = target.data['state']
    state.update(terraform_version='1.14.6', outputs={'guarded': {'value': 'original', 'type': 'string'}}, check_results=[
        {'object_kind': 'resource', 'config_addr': 'terraform_data.fixture', 'status': 'fail', 'objects': [
            {'object_addr': 'terraform_data.fixture["first"]', 'status': 'fail', 'failure_messages': ['first', 'second']},
            {'object_addr': 'terraform_data.fixture["second"]', 'status': 'pass'}]},
        {'object_kind': 'var', 'config_addr': 'var.agent_image', 'status': 'pass', 'objects': [
            {'object_addr': 'var.agent_image', 'status': 'pass'}]},
    ])
    state['resources'][-1]['instances'][0]['attributes'].update(ordered_values=['first', 'second'], enabled=True)
    return state


@pytest.mark.parametrize('reordered', ['checks', 'objects', 'both'])
def test_repeated_state_pull_order_does_not_block_complete_reconciliation(target, monkeypatch, reordered):
    original = copy.deepcopy(checked_state(target))
    real_command = app.command
    pulls = []

    def reordered_pull(args, directory):
        output = real_command(args, directory)
        if args[1:3] != ['state', 'pull']:
            return output
        state = json.loads(output)
        if len(pulls) % 2:
            if reordered in ('checks', 'both'):
                state['check_results'].reverse()
            if reordered in ('objects', 'both'):
                for check in state['check_results']:
                    check['objects'].reverse()
        pulls.append(copy.deepcopy(state))
        return json.dumps(state)

    monkeypatch.setattr(app, 'command', reordered_pull)
    receipt = target.run()
    assert receipt['status'] == 'verified'
    assert len(pulls) > 2 and pulls[0] != pulls[1]
    assert [c[1] for c in mutations(target)] == ['state', 'import', 'state', 'import']
    assert receipt['retained_metadata_before'] == receipt['retained_metadata_after']
    assert target.data['state']['check_results'] == original['check_results']
    assert target.data['state']['resources'][-3] == original['resources'][-1]
    assert 'state_comparison_failure' not in receipt
    for state in pulls:
        before_comparison = copy.deepcopy(state)
        app.comparison_state(state)
        assert state == before_comparison, 'Comparison must not rewrite pulled state evidence'


@pytest.mark.parametrize('change,field', [
    ('check-status', 'check_results'), ('check-field', 'check_results'), ('object-status', 'check_results'),
    ('object-value', 'check_results'), ('check-add-duplicate', 'check_results'), ('check-remove', 'check_results'),
    ('object-add-duplicate', 'check_results'), ('object-remove', 'check_results'), ('failure-order', 'check_results'),
    ('serial', 'serial'), ('lineage', 'lineage'), ('terraform-version', 'terraform_version'), ('format-version', 'version'),
    ('resource-order', 'resources'), ('resource-value', 'resources'), ('resource-list-order', 'resources'),
    ('resource-value-type', 'resources'), ('output-value', 'outputs'),
])
def test_actual_state_changes_still_refuse_before_mutation_with_safe_diagnosis(target, monkeypatch, change, field):
    checked_state(target)
    real_pull = app.pull
    pulls = []
    private_value = 'synthetic-private-value-must-not-appear-in-diagnostics'

    def changed_pull(*args):
        pulls.append(True)
        if len(pulls) == 2:
            state = target.data['state']
            check = state['check_results'][0]
            attributes = state['resources'][-1]['instances'][0]['attributes']
            if change == 'check-status':
                check['status'] = 'pass'
            elif change == 'check-field':
                check['additional_field'] = private_value
            elif change == 'object-status':
                check['objects'][0]['status'] = 'pass'
            elif change == 'object-value':
                check['objects'][0]['failure_messages'][0] = private_value
            elif change == 'check-add-duplicate':
                state['check_results'].append(copy.deepcopy(check))
            elif change == 'check-remove':
                state['check_results'].pop()
            elif change == 'object-add-duplicate':
                check['objects'].append(copy.deepcopy(check['objects'][0]))
            elif change == 'object-remove':
                check['objects'].pop()
            elif change == 'failure-order':
                check['objects'][0]['failure_messages'].reverse()
            elif change == 'serial':
                state['serial'] += 1
            elif change == 'lineage':
                state['lineage'] = 'another-state'
            elif change == 'terraform-version':
                state['terraform_version'] = '1.15.0'
            elif change == 'format-version':
                state['version'] = 5
            elif change == 'resource-order':
                state['resources'].reverse()
            elif change == 'resource-value':
                attributes['id'] = private_value
            elif change == 'resource-list-order':
                attributes['ordered_values'].reverse()
            elif change == 'resource-value-type':
                attributes['enabled'] = 1
            elif change == 'output-value':
                state['outputs']['guarded']['value'] = private_value
        return real_pull(*args)

    monkeypatch.setattr(app, 'pull', changed_pull)
    with pytest.raises(ValueError, match='state changed') as error:
        target.run()
    assert not mutations(target)
    assert not list(target.evidence.glob('before-*.tfstate'))
    receipt = json.loads(next(target.evidence.glob('reconciliation-*.json')).read_text())
    assert receipt['status'] == 'incomplete'
    diagnosis = receipt['state_comparison_failure']
    assert diagnosis['changed_top_level_fields'] == [field]
    assert diagnosis['expected_comparison_sha256'] != diagnosis['actual_comparison_sha256']
    assert private_value not in json.dumps(receipt) + str(error.value)


@pytest.mark.parametrize('field', ['check_results', 'objects'])
@pytest.mark.parametrize('before,after', [('missing', None), ('missing', []), (None, [])])
def test_comparison_preserves_missing_null_and_empty_collections(field, before, after):
    def state(value):
        result = {'check_results': [{}]} if field == 'objects' else {}
        owner = result['check_results'][0] if field == 'objects' else result
        if value != 'missing':
            owner[field] = value
        return result

    with pytest.raises(ValueError, match='state changed'):
        app.same_state(state(before), state(after))


def test_matching_ownership_is_noop(target):
    for suffix in ('id', 'key'):
        target.data['state']['resources'][0 if suffix == 'id' else 1] = resource(suffix, secret(suffix)['ARN'])
    assert {r['action'] for r in target.run()['operations']} == {'unchanged'}
    assert not mutations(target)
    assert not list(target.evidence.glob('before-*.tfstate'))


def test_first_install_with_no_state_or_containers_leaves_creation_to_terraform(target):
    target.data.update(state=None, secrets={})
    assert {r['action'] for r in target.run()['operations']} == {'fresh'}
    assert not mutations(target)


def test_first_install_can_adopt_existing_registered_containers_without_remove(target):
    target.data['state'] = None
    assert target.run()['status'] == 'verified'
    assert all(c[1] == 'import' for c in mutations(target))


def test_current_container_owned_elsewhere_cannot_be_double_imported(target):
    other = resource('id', secret('id')['ARN'])
    other['module'] = 'module.retained'
    target.data['state']['resources'].append(other)
    with pytest.raises(ValueError, match='already owned'):
        target.run()
    assert not mutations(target)


def test_supported_custom_environment_and_centralized_state_region(target, monkeypatch):
    target.data.update(state=None, secrets={})
    metadata = json.loads((target.backend / 'terraform.tfstate').read_text())
    metadata['backend']['config'].update(key='demo-2/modules/webhook-ingress/terraform.tfstate', region='us-west-2')
    (target.backend / 'terraform.tfstate').write_text(json.dumps(metadata))
    monkeypatch.setenv('ADP_STATE_REGION', 'us-west-2')
    result = app.reconcile(ACCOUNT, 'us-east-1', 'demo-2', target.evidence, [])
    assert result['status'] == 'verified'
    assert result['backend']['region'] == 'us-west-2'
    assert target.data['client_regions']['secretsmanager'] == 'us-east-1'
    assert target.data['client_regions']['s3'] == 'us-west-2'


@pytest.mark.parametrize('environment', ['../dev', 'foo/bar', 'Dev', ''])
def test_invalid_environment_cannot_redirect_original_state(target, environment):
    with pytest.raises(ValueError, match='Invalid App reconciliation target'):
        app.reconcile(ACCOUNT, 'us-east-1', environment, target.evidence, [])
    assert not target.data['calls']


@pytest.mark.parametrize('change', ['account', 'backend', 'denied', 'old_live', 'missing_current', 'wrong_name', 'provenance', 'deleted', 'different_app'])
def test_uncertain_or_foreign_ownership_never_mutates_state(target, change):
    if change == 'account':
        target.data['account'] = '999999999999'
    elif change == 'backend':
        (target.backend / 'terraform.tfstate').write_text(json.dumps({'backend': {'type': 'local', 'config': {}}}))
    elif change == 'denied':
        target.data['denied'] = True
    elif change == 'old_live':
        target.data['secrets']['old-live'] = secret('id', 'Old001')
    elif change == 'missing_current':
        target.data['secrets'].clear()
    elif change == 'wrong_name':
        target.data['secrets'][secret('id')['Name']]['Name'] = 'other'
    elif change == 'provenance':
        target.data['secrets'][secret('id')['Name']]['Tags'] = []
    elif change == 'deleted':
        target.data['secrets'][secret('id')['Name']]['DeletedDate'] = 'scheduled'
    elif change == 'different_app':
        target.data['secrets'][secret('id')['Name']]['Tags'][1]['Value'] = 'other-app'
    with pytest.raises(ValueError):
        target.run()
    assert not mutations(target)


def test_changed_credentials_after_remove_stop_before_import_and_keep_backup(target):
    target.data['change_after_remove'] = True
    with pytest.raises(ValueError, match='changed before import'):
        target.run()
    assert len(mutations(target)) == 1
    assert list(target.evidence.glob('before-*.tfstate'))


@pytest.mark.parametrize('args', [['-state=other'], ['-lock=false'], ['-var-file'], ['-backend-config=other']])
def test_import_arguments_cannot_redirect_or_unlock_state(target, args):
    with pytest.raises(ValueError):
        target.run(args)
    assert not target.data['calls']


@pytest.mark.parametrize('update', [True, False])
def test_real_shell_reconciles_before_plan_with_identical_ordered_inputs(tmp_path, update):
    source = (SCRIPTS.parents[1] / 'modules/agent-factory/webhook-ingress/scripts/deploy-webhook-ingress.sh').read_text()
    start = source.index('reconcile_github_app_secrets() {')
    function = source[start:source.index('\n}\n', start) + 3]
    marker = 'APP_IMPORT_ARGS=(-var-file=terraform.tfvars'
    start = source.index(marker)
    if not update:
        start = source.index(marker, start + 1)
    end = source.index('\n', source.index('reconcile_github_app_secrets "${APP_IMPORT_ARGS[@]}" "${TF_ARGS[@]}"', start))
    block = source[start:end]
    script_end = source[end:]
    assert script_end.lstrip().startswith('terraform_update_apply' if update else 'bash "$TF_WEBHOOK" apply')
    config = tmp_path / 'environments/dev/modules'
    config.mkdir(parents=True)
    (config / 'webhook-ingress.tfvars').write_text('')
    internal = tmp_path / 'internal'
    internal.mkdir()
    internal_file = internal / 'worker-installation-webhook-ingress.tfvars.json'
    internal_file.write_text('{}')
    captured = tmp_path / 'args'
    result = subprocess.run(['/bin/bash', '-euo', 'pipefail', '-c', '''
python3() { printf '%s\\0' "$@" > "$CAPTURED"; }
OVERLAY_ARGS=(-var-file=wiring-defaults.json -var-file=operator.tfvars)
TF_ARGS=(-var=agent_image=immutable-selected-image)
''' + function + '\n' + block], cwd=tmp_path, text=True, capture_output=True, timeout=10,
        env={'PATH': '/usr/bin:/bin', 'ACCOUNT_ID': ACCOUNT, 'AWS_REGION': 'us-east-1', 'ENVIRONMENT': 'dev',
             'REPO_ROOT': str(tmp_path), 'UPGRADE_RUN_DIR': str(tmp_path / 'preserved'),
             'ADP_WORKER_INSTALLATION_DIR': str(internal), 'CAPTURED': str(captured)})
    assert result.returncode == 0, result.stderr
    args = captured.read_bytes().decode().split('\0')[:-1]
    imported = [arg.removeprefix('--import-arg=') for arg in args if arg.startswith('--import-arg=')]
    if update:
        assert imported == ['-var-file=terraform.tfvars', '-var-file=wiring-defaults.json', '-var-file=operator.tfvars',
                            f'-var-file={tmp_path}/preserved/webhook-ingress.tfvars.json', f'-var-file={internal_file}',
                            '-var=agent_image=immutable-selected-image']
    else:
        assert imported == ['-var-file=terraform.tfvars', f'-var-file={config}/webhook-ingress.tfvars',
                            '-var=environment=dev', '-var=aws_region=us-east-1', '-var=agent_image=immutable-selected-image']
