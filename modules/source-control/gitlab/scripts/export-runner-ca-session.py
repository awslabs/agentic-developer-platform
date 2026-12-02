#!/usr/bin/env python3
"""Export the private GitLab CA through one owned, automatically closed SSM session.

Prepare a private plan from the three original Terraform backends, review its
root/role/network bindings, then execute the exact checksum. Credentials stay
on the Linux operator; only verified public HTTPS traffic traverses the host.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid
import xml.etree.ElementTree as ET

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('ca_exporter', HERE / 'export-runner-ca.py')
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)
DOCUMENT = 'AWS-StartPortForwardingSessionToRemoteHost'
RESPONSE_ENV = 'AWS_SSM_START_SESSION_RESPONSE_ADP_CA'
PLUGIN_VERSION = '1.2.896.0'
PLUGIN_SHA256 = '6f6971b0ea322215cb8b316cd290c09a13c916114149a6b4c65358c232be6130'
PLUGIN_LOG_CONFIG = Path('/usr/local/sessionmanagerplugin/seelog.xml')
SOURCES = ('export-runner-ca-session.py', 'export-runner-ca.py')


class SessionError(ValueError):
    """A non-sensitive failure code, never a provider error response."""


def require(condition, code):
    if not condition:
        raise SessionError(code)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def retain(path, value):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as stream:
        os.chmod(temporary, 0o600)
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def private_json(path, checksum=None):
    require(path.is_absolute() and path.is_file() and not path.is_symlink()
            and path.stat().st_mode & 0o077 == 0 and path.stat().st_size <= 131072, 'private_input_required')
    raw = path.read_bytes()
    require(checksum is None or sha(raw) == checksum, 'plan_checksum_mismatch')
    return json.loads(raw)


def policy_shape(value, key=None):
    """Ignore policy serialization order and IAM's singleton-list spelling."""
    if isinstance(value, str) and key in ('Action', 'NotAction', 'Resource', 'NotResource',
                                          'AWS', 'Service', 'Federated', 'aws:PrincipalArn'):
        value = [value]
    if isinstance(value, dict):
        return {name: policy_shape(item, name) for name, item in sorted(value.items())}
    if isinstance(value, list):
        return sorted((policy_shape(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    return value


def document_hash(value):
    if isinstance(value, str):
        value = json.loads(value)
    return sha(json.dumps(policy_shape(value), sort_keys=True).encode())


def validate_config(config):
    require(set(config) == {'operation_id', 'aws_profile', 'account_id', 'region', 'environment',
                            'operator_role_arn', 'state_bucket', 'state_keys', 'approved_root_file',
                            'approved_root_sha256', 'plugin_file'}, 'invalid_config_fields')
    for key, pattern in {'account_id': r'[0-9]{12}', 'region': r'[a-z]{2}(?:-[a-z]+)+-[0-9]+',
                         'aws_profile': r'[A-Za-z0-9_.@-]{1,100}', 'environment': r'(?:dev|staging|prod)',
                         'approved_root_sha256': r'[0-9a-f]{64}'}.items():
        require(isinstance(config.get(key), str) and re.fullmatch(pattern, config[key]), 'invalid_' + key)
    require(str(uuid.UUID(config['operation_id'])) == config['operation_id'], 'invalid_operation_id')
    require(re.fullmatch(r'arn:aws:iam::' + config['account_id'] + r':role/[A-Za-z0-9_+=,.@/-]+',
                         config['operator_role_arn']), 'invalid_operator_role')
    require(config['state_bucket'] == 'adp-terraform-state-' + config['account_id'], 'wrong_state_account')
    require(set(config['state_keys']) == {'gitlab', 'tls', 'exporter'}, 'original_backends_required')
    for key in config['state_keys'].values():
        require(isinstance(key, str) and re.fullmatch(re.escape(config['environment']) +
                r'/[A-Za-z0-9/_-]+\.tfstate', key) and '..' not in key, 'invalid_original_backend')
    require(len(set(config['state_keys'].values())) == 3, 'separate_original_backends_required')
    for key in ('approved_root_file', 'plugin_file'):
        require(Path(config[key]).is_absolute() and Path(config[key]).is_file(), 'invalid_' + key)
    require(sha(Path(config['approved_root_file']).read_bytes()) == config['approved_root_sha256'],
            'approved_root_mismatch')


def plugin_binding(path):
    binary = path.read_bytes()
    require(sha(binary) == PLUGIN_SHA256, 'unverified_session_plugin_binary')
    if PLUGIN_LOG_CONFIG.exists():
        raw = PLUGIN_LOG_CONFIG.read_bytes()
        logging_config = ET.fromstring(raw)
        require(logging_config.tag == 'seelog' and logging_config.get('minlevel') == 'off'
                and all(item.get('minlevel') == 'off' for item in logging_config.iter('exception')),
                'session_plugin_logging_must_be_off')
        log_binding = {'path': str(PLUGIN_LOG_CONFIG), 'sha256': sha(raw)}
    else:
        # The pinned source's default is minlevel=off. It never receives a
        # credential in argv; its optional file logger must also stay disabled.
        log_binding = {'path': str(PLUGIN_LOG_CONFIG), 'absent_default_logging_off': True}
    result = subprocess.run([str(path), '--version'], capture_output=True, timeout=5, check=False)
    require(result.returncode == 0 and result.stdout.decode().strip() == PLUGIN_VERSION,
            'unsupported_session_plugin_version')
    require(b'AWS_SSM_START_SESSION_RESPONSE' in binary, 'plugin_environment_interface_missing')
    require(Path('/proc/net/tcp').is_file() and Path('/proc/self/fd').is_dir(), 'linux_socket_ownership_required')
    return {'version': PLUGIN_VERSION, 'sha256': sha(binary), 'response_interface': RESPONSE_ENV, 'logging': log_binding,
            'response_in_argv': False}


def original_states(config, s3):
    states, receipts = {}, {}
    for name, key in config['state_keys'].items():
        response = s3.get_object(Bucket=config['state_bucket'], Key=key, ExpectedBucketOwner=config['account_id'])
        try:
            raw = response['Body'].read(16 * 1024 * 1024 + 1)
        finally:
            response['Body'].close()
        require(len(raw) <= 16 * 1024 * 1024 and response.get('ServerSideEncryption') in ('AES256', 'aws:kms'),
                'invalid_original_state')
        state = json.loads(raw)
        require(isinstance(state.get('serial'), int) and state['serial'] >= 0
                and str(uuid.UUID(state['lineage'])) == state['lineage'], 'invalid_state_identity')
        states[name] = state
        receipts[name] = {'key': key, 'sha256': sha(raw), 'lineage': state['lineage'], 'serial': state['serial'],
                          'version_id': response.get('VersionId'), 'request_id': response['ResponseMetadata']['RequestId']}
    return states, receipts


def owned(state, kind, name, index=None):
    matched = [item for resource in state['resources']
               if resource.get('mode') == 'managed' and not resource.get('module')
               and resource['type'] == kind and resource['name'] == name
               for item in resource['instances'] if item.get('index_key') == index]
    require(len(matched) == 1 and not matched[0].get('deposed'), 'original_resource_missing_or_ambiguous')
    return matched[0]['attributes']


def output(state, name):
    return state['outputs'][name]['value']


def original_bindings(config, states):
    gitlab, tls, role_state = (states[name] for name in ('gitlab', 'tls', 'exporter'))
    host = owned(gitlab, 'aws_instance', 'gitlab')
    alb = owned(gitlab, 'aws_lb', 'gitlab')
    listener = owned(gitlab, 'aws_lb_listener', 'https', 0)
    certificate = owned(tls, 'aws_acm_certificate', 'endpoint')
    root = owned(tls, 'tls_self_signed_cert', 'ca')['cert_pem']
    role = owned(role_state, 'aws_iam_role', 'runner_ca_exporter')
    grant = owned(gitlab, 'aws_iam_role_policy', 'runner_ca_exporter', 0)
    secret = owned(gitlab, 'aws_secretsmanager_secret', 'runner_ca')
    secret_policy = owned(gitlab, 'aws_secretsmanager_secret_policy', 'runner_ca')
    runner_url = output(gitlab, 'gitlab_runner_url')
    parsed = urlsplit(runner_url)
    require(parsed.scheme == 'https' and parsed.hostname == output(tls, 'gitlab_domain')
            and parsed.path in ('', '/gitlab') and not parsed.query and not parsed.fragment
            and not parsed.username and parsed.port in (None, 443), 'original_private_url_mismatch')
    require(sha(root.encode()) == config['approved_root_sha256'] == output(tls, 'root_certificate_sha256')
            and root == output(tls, 'root_certificate_pem'), 'original_root_mismatch')
    account, region = config['account_id'], config['region']
    require(alb['internal'] is True and alb['load_balancer_type'] == 'application'
            and alb['arn'].startswith(f'arn:aws:elasticloadbalancing:{region}:{account}:loadbalancer/app/')
            and output(gitlab, 'alb_arn') == alb['arn'] and output(gitlab, 'instance_id') == host['id']
            and listener['load_balancer_arn'] == alb['arn'] and listener['port'] == 443
            and listener['protocol'] == 'HTTPS' and listener['certificate_arn'] == certificate['arn']
            and certificate['arn'] == output(tls, 'certificate_arn')
            and certificate['arn'].startswith(f'arn:aws:acm:{region}:{account}:certificate/'),
            'original_tls_network_mismatch')
    require(role['arn'] == f'arn:aws:iam::{account}:role/{role["name"]}'
            and role['arn'] != config['operator_role_arn'] and grant['role'] == role['name']
            and secret['arn'] == output(gitlab, 'gitlab_runner_ca_secret_arn')
            and secret['name'] == f'adp/{config["environment"]}/gitlab/ca-chain'
            and re.fullmatch(re.escape(f'arn:aws:secretsmanager:{region}:{account}:secret:{secret["name"]}')
                             + r'-[A-Za-z0-9]{6}', secret['arn'])
            and secret_policy['secret_arn'] == secret['arn'], 'original_export_scope_mismatch')
    return {'instance_id': host['id'], 'subnet_id': host['subnet_id'], 'vpc_id': alb['vpc_id'],
            'alb_arn': alb['arn'], 'alb_dns_name': alb['dns_name'], 'alb_security_groups': sorted(alb['security_groups']),
            'listener_arn': listener['arn'], 'certificate_arn': certificate['arn'],
            'runner_url': runner_url, 'role_arn': role['arn'], 'role_id': role['unique_id'],
            'role_name': role['name'], 'role_trust_sha256': document_hash(role['assume_role_policy']),
            'role_boundary': role.get('permissions_boundary') or None,
            'policy_name': grant['name'], 'policy_sha256': document_hash(grant['policy']),
            'ca_secret_arn': secret['arn'], 'ca_secret_name': secret['name'],
            'ca_secret_policy_sha256': document_hash(secret_policy['policy'])}


def live_bindings(config, binding, sdk):
    identity = sdk.client('sts').get_caller_identity()
    iam = sdk.client('iam')
    operator = iam.get_role(RoleName=config['operator_role_arn'].rsplit('/', 1)[-1])['Role']
    require(identity['Account'] == config['account_id'] and operator['Arn'] == config['operator_role_arn']
            and identity['UserId'].split(':', 1)[0] == operator['RoleId'], 'wrong_operator_identity')
    reservations = sdk.client('ec2').describe_instances(InstanceIds=[binding['instance_id']])['Reservations']
    instances = [instance for reservation in reservations for instance in reservation['Instances']]
    require(len(instances) == 1 and instances[0]['InstanceId'] == binding['instance_id']
            and instances[0]['State']['Name'] == 'running' and instances[0]['VpcId'] == binding['vpc_id']
            and instances[0]['SubnetId'] == binding['subnet_id'], 'original_gitlab_host_not_ready')
    ssm = sdk.client('ssm')
    info = ssm.describe_instance_information(Filters=[{'Key': 'InstanceIds', 'Values': [binding['instance_id']]}])['InstanceInformationList']
    require(len(info) == 1 and info[0]['InstanceId'] == binding['instance_id'] and info[0]['PingStatus'] == 'Online'
            and tuple(int(part) for part in info[0]['AgentVersion'].split('.')) >= (3, 1, 1374, 0), 'ssm_target_not_ready')
    elb = sdk.client('elbv2')
    albs = elb.describe_load_balancers(LoadBalancerArns=[binding['alb_arn']])['LoadBalancers']
    require(len(albs) == 1 and albs[0]['LoadBalancerArn'] == binding['alb_arn']
            and albs[0]['DNSName'] == binding['alb_dns_name'] and albs[0]['VpcId'] == binding['vpc_id']
            and albs[0]['Scheme'] == 'internal' and albs[0]['Type'] == 'application'
            and albs[0]['State']['Code'] == 'active' and sorted(albs[0]['SecurityGroups']) == binding['alb_security_groups'],
            'original_alb_changed')
    listeners = elb.describe_listeners(ListenerArns=[binding['listener_arn']])['Listeners']
    require(len(listeners) == 1 and listeners[0]['ListenerArn'] == binding['listener_arn']
            and listeners[0]['LoadBalancerArn'] == binding['alb_arn'] and listeners[0]['Port'] == 443
            and listeners[0]['Protocol'] == 'HTTPS' and listeners[0]['Certificates'] == [{'CertificateArn': binding['certificate_arn']}],
            'original_https_listener_changed')
    role = iam.get_role(RoleName=binding['role_name'])['Role']
    require(role['Arn'] == binding['role_arn'] and role['RoleId'] == binding['role_id']
            and document_hash(role['AssumeRolePolicyDocument']) == binding['role_trust_sha256']
            and (role.get('PermissionsBoundary') or {}).get('PermissionsBoundaryArn') == binding['role_boundary'],
            'exporter_role_changed')
    policies = iam.list_role_policies(RoleName=binding['role_name'])
    attachments = iam.list_attached_role_policies(RoleName=binding['role_name'])
    require(not policies.get('IsTruncated') and policies['PolicyNames'] == [binding['policy_name']]
            and not attachments.get('IsTruncated') and attachments['AttachedPolicies'] == [], 'unexpected_exporter_grants')
    policy = iam.get_role_policy(RoleName=binding['role_name'], PolicyName=binding['policy_name'])['PolicyDocument']
    require(document_hash(policy) == binding['policy_sha256'], 'exporter_policy_changed')
    secrets = sdk.client('secretsmanager')
    metadata = secrets.describe_secret(SecretId=binding['ca_secret_arn'])
    require(metadata['ARN'] == binding['ca_secret_arn'] and metadata['Name'] == binding['ca_secret_name']
            and not metadata.get('DeletedDate'), 'ca_secret_changed')
    require(document_hash(secrets.get_resource_policy(SecretId=binding['ca_secret_arn'])['ResourcePolicy'])
            == binding['ca_secret_policy_sha256'], 'ca_resource_policy_changed')
    certificate = sdk.client('acm').get_certificate(CertificateArn=binding['certificate_arn'])
    bundle = exporter.validate_chain(certificate['Certificate'], certificate.get('CertificateChain'),
                                    config['approved_root_file'], config['approved_root_sha256'],
                                    urlsplit(binding['runner_url']).hostname)
    return {'operator_arn': identity['Arn'], 'operator_user_id': identity['UserId'],
            'ssm_agent_version': info[0]['AgentVersion'], 'validated_bundle_sha256': sha(bundle.encode()),
            'ca_version_stages_before': metadata.get('VersionIdsToStages', {})}


def prepare(config, sdk):
    validate_config(config)
    states, backends = original_states(config, sdk.client('s3'))
    binding = original_bindings(config, states)
    live = live_bindings(config, binding, sdk)
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        port = reserve.getsockname()[1]
    return {'schema_version': 1, 'created_at': time.time(), 'config': config, 'binding': binding,
            'original_backends': backends, 'live': live, 'local_port': port,
            'plugin': plugin_binding(Path(config['plugin_file'])),
            'source_sha256': {name: sha((HERE / name).read_bytes()) for name in SOURCES},
            'request': {'Target': binding['instance_id'], 'DocumentName': DOCUMENT,
                        'Reason': 'adp-gitlab-ca:' + config['operation_id'],
                        'Parameters': {'host': [binding['alb_dns_name']], 'portNumber': ['443'],
                                       'localPortNumber': [str(port)]}},
            'cleanup': 'Stop this plugin process group; terminate and verify this exact SSM session only.',
            'cloud_mutations': False}


def sessions(ssm, state, target):
    """Complete pagination or fail; an incomplete listing is never absence."""
    results, seen, token = [], set(), None
    for _ in range(100):
        args = {'State': state, 'Filters': [{'key': 'Target', 'value': target}], 'MaxResults': 50}
        if token:
            args['NextToken'] = token
        response = ssm.describe_sessions(**args)
        require(isinstance(response.get('Sessions'), list), 'session_listing_invalid')
        results.extend(response['Sessions'])
        token = response.get('NextToken')
        if not token:
            return results
        require(isinstance(token, str) and token not in seen, 'session_listing_incomplete')
        seen.add(token)
    raise SessionError('session_listing_incomplete')


def owned_sessions(ssm, plan, receipt):
    result = {}
    for state in ('Active', 'History'):
        for item in sessions(ssm, state, plan['binding']['instance_id']):
            if item.get('Reason') != plan['request']['Reason']:
                continue
            require(item.get('Target') == plan['binding']['instance_id']
                    and item.get('Owner') in (receipt['operator_arn'], receipt['operator_user_id'])
                    and item.get('DocumentName') == DOCUMENT
                    and receipt['started_at'] - 5 <= item['StartDate'].timestamp() <= time.time() + 5,
                    'ambiguous_session_ownership')
            session_id = item.get('SessionId')
            require(isinstance(session_id, str) and re.fullmatch(r'[A-Za-z0-9_.:@/-]{1,200}', session_id),
                    'session_identity_invalid')
            if session_id in result:
                require(result[session_id]['Target'] == item['Target'] and result[session_id]['Owner'] == item['Owner'],
                        'ambiguous_session_ownership')
            result[session_id] = item
    require(len(result) <= 1, 'multiple_run_owned_sessions')
    return result


def await_owned_session(ssm, plan, receipt):
    for _ in range(20):
        found = owned_sessions(ssm, plan, receipt)
        if found or receipt.get('start_attempted') is False:
            return found
        time.sleep(0.2)
    return {}


def process_identity(pid):
    directory = Path('/proc') / str(pid)
    fields = (directory / 'stat').read_text().rsplit(') ', 1)[1].split()
    executable = (directory / 'exe').stat()
    return {'pid': pid, 'start_ticks': fields[19], 'process_group': int(fields[2]),
            'executable_device': executable.st_dev, 'executable_inode': executable.st_ino,
            'argv_sha256': sha((directory / 'cmdline').read_bytes())}


def stop_recorded_plugin(receipt):
    original = receipt.get('plugin_process')
    if not original:
        verify_plugin_closed(receipt)
        return
    try:
        current = process_identity(original['pid'])
    except FileNotFoundError:
        verify_plugin_closed(receipt)
        return
    # A reused PID belongs to someone else; never signal it.
    if current != original:
        verify_plugin_closed(receipt)
        return
    require(current['process_group'] == current['pid'], 'plugin_process_group_changed')
    os.killpg(current['pid'], signal.SIGTERM)
    for _ in range(10):
        time.sleep(0.1)
        try:
            if process_identity(current['pid']) != original:
                verify_plugin_closed(receipt)
                return
        except FileNotFoundError:
            verify_plugin_closed(receipt)
            return
    require(process_identity(current['pid']) == original, 'plugin_process_identity_changed')
    os.killpg(current['pid'], signal.SIGKILL)
    for _ in range(10):
        time.sleep(0.1)
        try:
            if process_identity(current['pid']) != original:
                verify_plugin_closed(receipt)
                return
        except FileNotFoundError:
            verify_plugin_closed(receipt)
            return
    raise SessionError('plugin_process_shutdown_not_verified')


def process_sockets(pid):
    socket_ids = set()
    for descriptor in (Path('/proc') / str(pid) / 'fd').iterdir():
        try:
            link = descriptor.readlink().as_posix()
        except OSError:
            continue
        if re.fullmatch(r'socket:\[[0-9]+\]', link):
            socket_ids.add(link[8:-1])
    return socket_ids


def listening_inodes(port):
    result = {}
    for table in ('tcp', 'tcp6'):
        for line in (Path('/proc/net') / table).read_text().splitlines()[1:]:
            fields = line.split()
            host, local_port = fields[1].split(':')
            if fields[3] != '0A' or int(local_port, 16) != port:
                continue
            result[fields[9]] = (table, host)
    return result


def owned_listener_inodes(pid, port):
    socket_ids = process_sockets(pid)
    listeners = listening_inodes(port)
    require(all(table == 'tcp' and host == '0100007F' and inode in socket_ids
                for inode, (table, host) in listeners.items()), 'forward_listener_not_owned_loopback')
    return sorted(listeners)


def listener_snapshot(pid, port):
    """Reject wildcard, external and another process's listeners."""
    return bool(owned_listener_inodes(pid, port))


def verify_plugin_closed(receipt):
    require(not receipt.get('plugin_launch_attempted') or bool(receipt.get('plugin_process')),
            'plugin_process_identity_unresolved')
    original_inodes = set(receipt.get('plugin_listener_inodes', []))
    require(not original_inodes.intersection(listening_inodes(receipt['local_port'])), 'plugin_port_shutdown_not_verified')
    receipt['plugin_cleanup_verified'] = True


def wait_forward(process, port):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        require(process.poll() is None, 'session_plugin_exited')
        if listener_snapshot(process.pid, port):
            return
        time.sleep(0.1)
    raise SessionError('session_forward_not_ready')


def stop_plugin(process):
    if process is None or process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=2)
    except ProcessLookupError:
        process.wait(timeout=2)


def cleanup_session(ssm, plan, receipt):
    found = await_owned_session(ssm, plan, receipt)
    expected = receipt.get('session_id')
    require(not expected or not found or set(found) == {expected}, 'session_response_identity_mismatch')
    if not expected and found:
        expected = next(iter(found))
        receipt['session_id'] = expected
    if not expected:
        # StartSession has no client token. Missing evidence after an ambiguous
        # start remains unresolved, rather than permission to start again.
        require(receipt.get('start_attempted') is False, 'session_start_unresolved')
        receipt['session_cleanup_verified'] = True
        return
    require(expected in found, 'session_ownership_not_visible')
    if found[expected].get('Status') != 'Terminated':
        receipt['termination_attempted'] = True
        try:
            response = ssm.terminate_session(SessionId=expected)
            receipt['termination_response_matched'] = response.get('SessionId') == expected
        except Exception:
            # Reconcile an accepted-but-lost termination response too.
            receipt['termination_response_matched'] = False
    for _ in range(10):
        active = sessions(ssm, 'Active', plan['binding']['instance_id'])
        final = owned_sessions(ssm, plan, receipt)
        if (not any(item.get('SessionId') == expected for item in active)
                and set(final) == {expected} and final[expected].get('Status') == 'Terminated'):
            receipt['session_cleanup_verified'] = True
            return
        time.sleep(0.2)
    raise SessionError('session_termination_not_verified')


def plugin_environment(response, config):
    # No proxies, extra stream hosts or inherited credential variables enter
    # the plugin. It receives only the local operator profile and stream token.
    env = {name: os.environ[name] for name in ('HOME', 'PATH', 'LANG', 'LC_ALL') if name in os.environ}
    env.update(AWS_PROFILE=config['aws_profile'], AWS_REGION=config['region'], AWS_DEFAULT_REGION=config['region'])
    env[RESPONSE_ENV] = json.dumps({key: response[key] for key in ('SessionId', 'StreamUrl', 'TokenValue')})
    return env


def verify_plan(plan, sdk):
    require(plan.get('schema_version') == 1 and 0 <= time.time() - plan['created_at'] <= 1200, 'plan_expired_or_invalid')
    config = plan['config']
    validate_config(config)
    require(plan['source_sha256'] == {name: sha((HERE / name).read_bytes()) for name in SOURCES}, 'export_source_changed')
    require(plan['plugin'] == plugin_binding(Path(config['plugin_file'])), 'session_plugin_changed')
    require(type(plan['local_port']) is int and 1024 <= plan['local_port'] <= 65535, 'invalid_local_port')
    states, current = original_states(config, sdk.client('s3'))
    require(all({key: current[name][key] for key in ('key', 'sha256', 'lineage', 'serial', 'version_id')}
                == {key: plan['original_backends'][name][key] for key in ('key', 'sha256', 'lineage', 'serial', 'version_id')}
                for name in current), 'original_backend_changed')
    require(original_bindings(config, states) == plan['binding'], 'original_bindings_changed')
    live = live_bindings(config, plan['binding'], sdk)
    require(live['validated_bundle_sha256'] == plan['live']['validated_bundle_sha256']
            and live['ca_version_stages_before'] == plan['live']['ca_version_stages_before'], 'ca_changed_since_review')
    require(plan['request'] == {'Target': plan['binding']['instance_id'], 'DocumentName': DOCUMENT,
                'Reason': 'adp-gitlab-ca:' + config['operation_id'],
                'Parameters': {'host': [plan['binding']['alb_dns_name']], 'portNumber': ['443'],
                               'localPortNumber': [str(plan['local_port'])]}}, 'session_request_changed')
    return live


def execute(plan, sdk, *, session_factory=None):
    from botocore.config import Config
    live = verify_plan(plan, sdk)
    config = plan['config']
    path = Path(plan['execution_path'])
    require(path.is_absolute() and path.parent.is_dir() and path.parent.stat().st_mode & 0o077 == 0,
            'private_execution_directory_required')
    # A copied plan still names the original durable execution journal. Never
    # replay a completed or ambiguous StartSession under the same operation.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
        json.dump({'status': 'claimed', 'operation_id': config['operation_id']}, stream)
    receipt = {'operation_id': config['operation_id'], 'status': 'starting', 'started_at': time.time(),
               'operator_arn': live['operator_arn'], 'operator_user_id': live['operator_user_id'],
               'operator_role_arn': config['operator_role_arn'],
               'operator_role_id': live['operator_user_id'].split(':', 1)[0],
               'local_port': plan['local_port'],
               'start_attempted': False, 'session_cleanup_verified': False, 'ca_export_verified': False}
    retain(path, receipt)
    # StartSession is non-idempotent. Disable SDK retries as well as application
    # retries; discovery/cleanup is the only recovery for a missing response.
    client_config = Config(retries={'total_max_attempts': 1}, connect_timeout=5, read_timeout=10)
    ssm = sdk.client('ssm', config=client_config)
    process, failure = None, None
    watched = (signal.SIGALRM, signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    old_signals = {number: signal.getsignal(number) for number in watched}
    def expired(signum, frame):
        raise SessionError('ca_session_deadline' if signum == signal.SIGALRM else 'ca_session_interrupted')
    for number in watched:
        signal.signal(number, expired)
    signal.alarm(120)
    try:
        require(not owned_sessions(ssm, plan, receipt), 'operation_session_already_exists')
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', plan['local_port']))
        receipt['start_attempted'] = True
        retain(path, receipt)
        response = ssm.start_session(**plan['request'])
        session_id = response.get('SessionId')
        require(isinstance(session_id, str) and re.fullmatch(r'[A-Za-z0-9_.:@/-]{1,200}', session_id), 'session_response_invalid')
        receipt['session_id'] = session_id
        retain(path, receipt)
        stream = urlsplit(response.get('StreamUrl', ''))
        require(stream.scheme == 'wss' and stream.hostname == f'ssmmessages.{config["region"]}.amazonaws.com'
                and stream.path == '/v1/data-channel/' + session_id and not stream.username
                and stream.port in (None, 443) and isinstance(response.get('TokenValue'), str)
                and 0 < len(response['TokenValue']) <= 16384, 'session_response_invalid')
        owned_now = await_owned_session(ssm, plan, receipt)
        require(set(owned_now) == {session_id}, 'session_ownership_not_visible')
        require(plan['plugin'] == plugin_binding(Path(config['plugin_file'])), 'session_plugin_changed')
        args = [config['plugin_file'], RESPONSE_ENV, config['region'], 'StartSession', config['aws_profile'],
                json.dumps(plan['request']), f'https://ssm.{config["region"]}.amazonaws.com']
        receipt['plugin_launch_attempted'] = True
        retain(path, receipt)
        process = subprocess.Popen(args, env=plugin_environment(response, config), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        del response
        receipt['plugin_process'] = process_identity(process.pid)
        retain(path, receipt)
        wait_forward(process, plan['local_port'])
        receipt['plugin_listener_inodes'] = owned_listener_inodes(process.pid, plan['local_port'])
        require(bool(receipt['plugin_listener_inodes']), 'session_forward_not_ready')
        receipt['loopback_listener_verified'] = True
        receipt['status'] = 'exporting'
        retain(path, receipt)
        assumed = sdk.client('sts', config=client_config).assume_role(RoleArn=plan['binding']['role_arn'],
            RoleSessionName='adp-ca-' + config['operation_id'], DurationSeconds=900)
        if session_factory is None:
            import boto3
            session_factory = boto3.session.Session
        credentials = assumed['Credentials']
        local_exporter = session_factory(aws_access_key_id=credentials['AccessKeyId'],
                                        aws_secret_access_key=credentials['SecretAccessKey'],
                                        aws_session_token=credentials['SessionToken'], region_name=config['region'])
        exporter_identity = local_exporter.client('sts', config=client_config).get_caller_identity()
        require(exporter_identity['Account'] == config['account_id']
                and exporter_identity['UserId'].split(':', 1)[0] == plan['binding']['role_id'], 'wrong_exporter_identity')
        result = exporter.export_ca(local_exporter.client('acm', config=client_config),
            local_exporter.client('secretsmanager', config=client_config), config['environment'],
            plan['binding']['certificate_arn'], plan['binding']['runner_url'], config['approved_root_file'],
            config['approved_root_sha256'], ssm_local_port=plan['local_port'], client_request_token=config['operation_id'])
        receipt.update(ca_export_verified=True, ca_version_id=result['version_id'], status='exported')
        retain(path, receipt)
    except (SessionError, exporter.CaExportError) as error:
        failure = str(error)
    except Exception:
        failure = 'ca_session_provider_unavailable'
    finally:
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, signal.SIG_IGN)
        signal.alarm(45)
        try:
            stop_plugin(process)
            verify_plugin_closed(receipt)
        except Exception:
            failure = 'session_plugin_shutdown_unverified'
        try:
            cleanup_session(ssm, plan, receipt)
        except SessionError as error:
            failure = str(error)
        except Exception:
            failure = 'session_cleanup_provider_unavailable'
        receipt['status'] = 'complete' if not failure and receipt['ca_export_verified'] else 'failed'
        if failure:
            receipt['error'] = failure
        try:
            retain(path, receipt)
        finally:
            signal.alarm(0)
            for number, handler in old_signals.items():
                signal.signal(number, handler)
    require(not failure, failure or 'ca_export_not_verified')
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='mode', required=True)
    prep = modes.add_parser('prepare')
    prep.add_argument('--config', type=Path, required=True)
    prep.add_argument('--plan', type=Path, required=True)
    for mode in ('execute', 'cleanup'):
        command = modes.add_parser(mode)
        command.add_argument('--plan', type=Path, required=True)
        command.add_argument('--plan-sha256', required=True)
    args = parser.parse_args(argv)
    previous = logging.root.manager.disable
    old_umask = os.umask(0o077)
    try:
        logging.disable(max(previous, logging.CRITICAL))
        import boto3
        from botocore.config import Config
        if args.mode == 'prepare':
            config = private_json(args.config)
        else:
            plan = private_json(args.plan, args.plan_sha256)
            config = plan['config']
        if args.mode != 'cleanup':
            validate_config(config)
        sdk = boto3.session.Session(profile_name=config['aws_profile'], region_name=config['region'])
        if args.mode == 'prepare':
            require(args.plan.is_absolute() and args.plan.parent.is_dir()
                    and args.plan.parent.stat().st_mode & 0o077 == 0 and not args.plan.exists(), 'new_private_plan_required')
            plan = prepare(config, sdk)
            plan['execution_path'] = str(args.plan.parent / ('ca-session-' + config['operation_id'] + '.json'))
            retain(args.plan, plan)
            print(json.dumps({'status': 'prepared', 'plan': str(args.plan), 'sha256': sha(args.plan.read_bytes())}))
        elif args.mode == 'execute':
            receipt = execute(plan, sdk)
            print(json.dumps({'status': receipt['status'], 'receipt': plan['execution_path'],
                              'ca_export_verified': receipt['ca_export_verified'],
                              'session_cleanup_verified': receipt['session_cleanup_verified']}))
        else:
            # Recovery never starts a new session or promotes an old CA export
            # to a new execution result. It reconciles only the original run.
            path = Path(plan['execution_path'])
            receipt = private_json(path)
            identity = sdk.client('sts').get_caller_identity()
            operator = sdk.client('iam').get_role(RoleName=config['operator_role_arn'].rsplit('/', 1)[-1])['Role']
            require(identity['Account'] == config['account_id'] and operator['Arn'] == config['operator_role_arn']
                    == receipt['operator_role_arn'] and operator['RoleId'] == receipt['operator_role_id']
                    == identity['UserId'].split(':', 1)[0] and receipt['operation_id'] == config['operation_id'],
                    'wrong_cleanup_operator')
            require(receipt['local_port'] == plan['local_port'], 'cleanup_port_binding_changed')
            ssm = sdk.client('ssm', config=Config(retries={'total_max_attempts': 1}, connect_timeout=5, read_timeout=10))
            process_failure = None
            try:
                stop_recorded_plugin(receipt)
            except Exception:
                process_failure = 'plugin_process_shutdown_not_verified'
            try:
                cleanup_session(ssm, plan, receipt)
            finally:
                retain(path, receipt)
            require(process_failure is None, process_failure)
            receipt['recovery_cleanup_verified'] = True
            retain(path, receipt)
            print(json.dumps({'status': 'cleanup_verified', 'receipt': str(path)}))
        return 0
    except (SessionError, exporter.CaExportError) as error:
        print(str(error), file=sys.stderr)
        return 2
    except Exception:
        print('ca_session_unavailable', file=sys.stderr)
        return 3
    finally:
        os.umask(old_umask)
        logging.disable(previous)


if __name__ == '__main__':
    raise SystemExit(main())
