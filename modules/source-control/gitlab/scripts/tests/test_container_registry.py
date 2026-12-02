"""Registry maintenance must preserve identity and fail closed on ambiguity."""
import copy
import importlib.util
import json
import re
from pathlib import Path
from unittest import mock

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("registry", SCRIPTS / "configure-container-registry.py")
registry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(registry)
TEMPLATE = (SCRIPTS.parent / "infra/templates/container_registry.rb.tpl").read_text()
BACKUP = (SCRIPTS.parent / "infra/templates/backup_script.sh.tpl").read_text()
BUCKET = "adp-test-gitlab-backups-123456789012"
PORTAL = "https://d1234.cloudfront.net"
REGISTRY = "https://d9876.cloudfront.net"
MAIN = ("external_url '" + PORTAL + "/gitlab'\nnginx['custom_gitlab_server_config'] = \"location /-/health {}\"\n\n\n").encode()


def fixture(tmp_path):
    for name in registry.IDENTITY_FILES:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"gitlab_rails": {"secret_key_base": "retained-test-secret"}}) if name.endswith("secrets.json") else "retained identity")
    (tmp_path / "etc/gitlab/gitlab.rb").write_bytes(MAIN)
    (tmp_path / "var/opt/gitlab").mkdir(parents=True)
    (tmp_path / "var/log").mkdir(parents=True)
    backup = tmp_path / "opt/gitlab-backup/backup.sh"
    backup.parent.mkdir(parents=True)
    desired = registry.render_backup(BACKUP, BUCKET)
    backup.write_bytes(re.sub(rb"# ADP_REGISTRY_CONFIG_BACKUP_BEGIN\n.*?# ADP_REGISTRY_CONFIG_BACKUP_END\n\n", b"", desired, flags=re.S))
    backup.chmod(0o755)
    return tmp_path


def test_fragment_appends_one_location_without_second_nginx_server():
    rendered = registry.render(TEMPLATE, REGISTRY)
    assert b"registry_nginx['enable'] = false" in rendered
    assert b"127.0.0.1:5000" in rendered
    after = registry.configuration(MAIN, None, rendered, PORTAL)
    assert after.startswith(MAIN)
    comments = MAIN + b"# Documentation describes location /v2/ { }\n"
    assert registry.configuration(comments, None, rendered, PORTAL).startswith(comments)
    assert registry.configuration(after, rendered, rendered, PORTAL) == after


@pytest.mark.parametrize("source,fragment", [
    (MAIN + b"from_file '/externally-owned.rb'\n", None),
    (MAIN + b"registry['enable'] = true\n", None),
    (MAIN + b'nginx["custom_gitlab_server_config"] = "location /v2/ { }"\n', None),
    (MAIN + registry.INCLUDE.encode() + b"\n", b"foreign"),
    (MAIN, b"orphaned fragment"),
])
def test_external_configuration_is_never_overwritten(source, fragment):
    with pytest.raises(ValueError):
        registry.configuration(source, fragment, registry.render(TEMPLATE, REGISTRY), PORTAL)


@pytest.mark.parametrize("url", ["http://d1234.cloudfront.net", "https://foreign.example", "https://d1234.cloudfront.net/gitlab", "https://user@d1234.cloudfront.net"])
def test_registry_hostname_binding_rejects_different_origin(url):
    with pytest.raises(ValueError):
        registry.render(TEMPLATE, url)


def test_reconfigure_preserves_all_original_bytes_and_identity(tmp_path):
    root = fixture(tmp_path)
    with mock.patch.object(registry.subprocess, "check_output", return_value="19.5.1-ce.0"), mock.patch.object(registry.subprocess, "run") as reconfigure:
        selected = registry.plan(root, TEMPLATE, PORTAL, "19.5.1-ce.0", BACKUP, BUCKET, REGISTRY)
        result = registry.apply(root, TEMPLATE, selected, BACKUP)
        reconfigure.assert_called_once()
        assert result["status"] == "configured"
        assert (root / "opt/gitlab-backup/backup.sh").read_bytes() == registry.render_backup(BACKUP, BUCKET)
        assert (root / "opt/gitlab-backup/backup.sh").stat().st_mode & 0o777 == 0o755
        assert (root / "etc/gitlab/gitlab.rb").read_bytes().startswith(MAIN)
        assert (root / "etc/gitlab/gitlab.rb.adp-registry-before").read_bytes() == MAIN
        assert registry.apply(root, TEMPLATE, registry.plan(root, TEMPLATE, PORTAL, "19.5.1-ce.0", BACKUP, BUCKET, REGISTRY), BACKUP)["status"] == "unchanged"
        reconfigure.assert_called_once()
        with pytest.raises(ValueError, match="changed since"):
            registry.apply(root, TEMPLATE, selected, BACKUP)


def test_changed_identity_after_plan_stops_before_config_write(tmp_path):
    root = fixture(tmp_path)
    with mock.patch.object(registry.subprocess, "check_output", return_value="19.5.1-ce.0"), mock.patch.object(registry.subprocess, "run") as reconfigure:
        selected = registry.plan(root, TEMPLATE, PORTAL, "19.5.1-ce.0", BACKUP, BUCKET, REGISTRY)
        (root / registry.IDENTITY_FILES[-1]).write_text("concurrent identity change")
        with pytest.raises(ValueError, match="changed since"):
            registry.apply(root, TEMPLATE, selected, BACKUP)
        reconfigure.assert_not_called()
        assert (root / "etc/gitlab/gitlab.rb").read_bytes() == MAIN


def test_failed_reconfigure_is_preserved_and_fresh_plan_cannot_replay(tmp_path):
    root = fixture(tmp_path)
    with mock.patch.object(registry.subprocess, "check_output", return_value="19.5.1-ce.0"), mock.patch.object(registry.subprocess, "run", side_effect=RuntimeError("failed")) as reconfigure:
        with pytest.raises(RuntimeError):
            registry.apply(root, TEMPLATE, registry.plan(root, TEMPLATE, PORTAL, "19.5.1-ce.0", BACKUP, BUCKET, REGISTRY), BACKUP)
        receipt = json.loads((root / "var/opt/gitlab/adp-container-registry-receipt.json").read_text())
        assert receipt["status"] == "reconfigure_incomplete"
        with pytest.raises(ValueError, match="incomplete"):
            registry.apply(root, TEMPLATE, registry.plan(root, TEMPLATE, PORTAL, "19.5.1-ce.0", BACKUP, BUCKET, REGISTRY), BACKUP)
        reconfigure.assert_called_once()


maintenance_spec = importlib.util.spec_from_file_location('registry_maintenance', SCRIPTS / 'deploy-container-registry.py')
maintenance = importlib.util.module_from_spec(maintenance_spec)
maintenance_spec.loader.exec_module(maintenance)


def test_legacy_adoption_only_permits_complete_zero_resource_changes():
    maintenance.guard_gitlab({'output_changes': {'release_configuration': {'actions': ['create']}}, 'resource_changes': []})
    for kind in ('aws_iam_role_policy', 'aws_instance', 'aws_ssm_parameter'):
        with pytest.raises(maintenance.deploy.InstallError, match='zero-resource-change'):
            maintenance.guard_gitlab({'resource_changes': [{'address':kind+'.existing','type':kind,'change':{'actions':['update']}}]})


def test_registry_endpoint_guard_rejects_any_change():
    with pytest.raises(maintenance.deploy.InstallError, match='cannot change'):
        maintenance.guard_endpoint({'resource_changes':[{'address':'aws_cloudfront_distribution.gitlab','change':{'actions':['create']}}]})


def test_selected_inputs_preserve_existing_runner_and_profile_identities():
    retained = {'environment':'dev','aws_region':'us-east-1','cloudfront_domain':'d1234.cloudfront.net',
                'gitlab_package_version':'19.5.1-ce.0','backup_enabled':True,
                'runner_manager_role_arns':{'42':'existing-manager'}}
    previous = {'runner_manager_role_arns':{'42':'existing-manager'}}
    selected = maintenance.selected_inputs(retained, environment='dev',region='us-east-1',domain='d1234.cloudfront.net',previous=previous)
    assert selected == {**retained,'container_registry_enabled':True}
    retained['runner_manager_role_arns'] = {}
    with pytest.raises(maintenance.deploy.InstallError, match='differs'):
        maintenance.selected_inputs(retained, environment='dev',region='us-east-1',domain='d1234.cloudfront.net',previous=previous)


def test_maintenance_preserves_both_supported_original_lock_mechanisms():
    original = {'bucket':'adp-terraform-state-123456789012','key':'dev/modules/gitlab/terraform.tfstate','region':'us-east-1','encrypt':True}
    for mode in ({'use_lockfile':True},{'dynamodb_table':'adp-terraform-locks'}):
        value = {**original,**mode}
        assert maintenance.retained_backend(value,account='123456789012',environment='dev',region='us-east-1',module='gitlab') == value
    for delta in ({}, {'use_lockfile':False}, {'use_lockfile':True,'profile':'other'}, {'use_lockfile':True,'key':'different'}):
        with pytest.raises(maintenance.deploy.InstallError):
            maintenance.retained_backend({**original,**delta},account='123456789012',environment='dev',region='us-east-1',module='gitlab')


def test_older_canonical_backup_preserves_comment_newline_and_adds_only_registry_artifact():
    desired = registry.render_backup(BACKUP, BUCKET)
    old = re.sub(rb"# ADP_REGISTRY_CONFIG_BACKUP_BEGIN\n.*?# ADP_REGISTRY_CONFIG_BACKUP_END\n\n", b"", desired, flags=re.S)
    old = old.replace(b"# Installed by Terraform; invoked by the configured SSM maintenance window.", b"# Installed by Terraform; runs daily via cron at 02:00 UTC.") + b"\n"
    after = registry.backup_configuration(old, BACKUP, BUCKET)
    assert re.sub(rb"# ADP_REGISTRY_CONFIG_BACKUP_BEGIN\n.*?# ADP_REGISTRY_CONFIG_BACKUP_END\n\n", b"", after, flags=re.S) == old
    with pytest.raises(ValueError, match="differs"):
        registry.backup_configuration(old + b"# unreviewed custom script\n", BACKUP, BUCKET)


def endpoint_fixture():
    behavior = {'TargetOriginId':'gitlab','ViewerProtocolPolicy':'https-only',
        'CachePolicyId':'4135ea2d-6df8-44a3-9df3-4b5a84be39ad','OriginRequestPolicyId':'216adef6-5c7f-47e4-b989-5492eafa07d3',
        'Compress':False,'AllowedMethods':{'Items':['DELETE','GET','HEAD','OPTIONS','PATCH','POST','PUT']}}
    distribution = {'Id':'EORIGINAL','DomainName':'d9876.cloudfront.net','Status':'Deployed','DistributionConfig':{
        'Enabled':True,'Origins':{'Items':[{'Id':'gitlab','DomainName':'original.internal','OriginPath':'/gitlab','VpcOriginConfig':{'VpcOriginId':'vo_ORIGINAL'}}]},
        'DefaultCacheBehavior':behavior}}
    descriptor = {'version':1,'canonical_url':PORTAL+'/gitlab','endpoint_url':REGISTRY,'distribution_id':'EORIGINAL','origin_id':'vo_ORIGINAL','origin_path':'/gitlab'}
    kwargs = dict(canonical_url=PORTAL+'/gitlab',endpoint_url=REGISTRY,origin_dns='original.internal',origin_id='vo_ORIGINAL')
    return descriptor,distribution,kwargs


def test_existing_native_endpoint_must_preserve_real_registry_protocol_and_origin_identity():
    descriptor,distribution,kwargs = endpoint_fixture()
    assert maintenance.endpoint_binding(descriptor,distribution,**kwargs)['status'] == 'verified'
    for key,value in [('CachePolicyId','cached'),('OriginRequestPolicyId','strips-auth'),('ViewerProtocolPolicy','allow-all'),
                      ('ResponseHeadersPolicyId','rewrites-challenge'),('AllowedMethods',{'Items':['GET','HEAD']})]:
        wrong = copy.deepcopy(distribution)
        wrong['DistributionConfig']['DefaultCacheBehavior'][key] = value
        with pytest.raises(maintenance.deploy.InstallError, match='contract differs'):
            maintenance.endpoint_binding(descriptor,wrong,**kwargs)
    wrong = copy.deepcopy(distribution)
    wrong['DistributionConfig']['Origins']['Items'][0]['OriginPath'] = '/foreign'
    with pytest.raises(maintenance.deploy.InstallError, match='original deployed'):
        maintenance.endpoint_binding(descriptor,wrong,**kwargs)


def test_endpoint_change_after_planning_stops_before_host_reconfiguration(tmp_path):
    from types import SimpleNamespace
    installer = object.__new__(maintenance.RegistryInstaller)
    installer.work = tmp_path
    installer.args = SimpleNamespace(plan_only=False, endpoint_inputs=tmp_path / 'endpoint-inputs.json')
    installer.receipt = {'stages': {name + '-plan': {'plan_sha256':'fresh-hash'}
        for name in ('gitlab','gitlab-integration-endpoint')}}
    installer.discover_registry = mock.Mock()
    installer.plan_original = mock.Mock(return_value=(tmp_path, tmp_path / 'fresh.tfplan'))
    installer.host = mock.Mock(return_value={'change_required':True})
    installer.record = mock.Mock()
    installer.terraform = mock.Mock()
    installer.verify_endpoint_binding = mock.Mock(side_effect=maintenance.deploy.InstallError('Concurrent endpoint change'))
    with mock.patch.object(maintenance.deploy,'digest',return_value='fresh-hash'):
        with pytest.raises(maintenance.deploy.InstallError, match='Concurrent endpoint'):
            installer.run()
    installer.host.assert_called_once_with('plan')
    assert installer.terraform.call_count == 2


@pytest.mark.parametrize("startup_status", [None, 502, 503, 504])
def test_health_uses_native_registry_and_canonical_auth_with_pull_only_scope(startup_status):
    import io
    import boto3
    class Response(io.StringIO):
        def __init__(self, status, value=None, headers=None):
            super().__init__(json.dumps(value or {}))
            self.status, self.headers = status, headers or {}
    repository = 'tenant/product/repo'
    headers = {'Docker-Distribution-Api-Version':'registry/2.0'}
    responses = [
        Response(401,headers={**headers,'WWW-Authenticate':'Bearer realm="'+PORTAL+'/gitlab/jwt/auth",service="container_registry"'}),
        Response(200,{'username':'adp-home-reconciler','is_admin':True}),
        Response(200,{'path_with_namespace':repository,'container_registry_image_prefix':'d9876.cloudfront.net/'+repository}),
        Response(200,{'token':'ephemeral-test-bearer'}), Response(200,headers=headers),
        Response(404,{'errors':[{'code':'NAME_UNKNOWN'}]}), Response(401), Response(401),
    ]
    if startup_status:
        responses.insert(1, Response(startup_status))
    client = mock.Mock()
    client.get_secret_value.return_value = {'SecretString':'existing-test-credential'}
    with mock.patch.object(boto3,'client',return_value=client), mock.patch.object(registry,'response',side_effect=responses) as calls, mock.patch.object(registry.time, 'sleep') as sleep:
        result = registry.verify(PORTAL,'test','us-east-1',repository,REGISTRY)
    assert result['status'] == 'verified' and result['image_writes'] == result['credential_operations'] == 0
    requests = [call.args[1] for call in calls.call_args_list]
    if startup_status:
        assert requests[1] is requests[2]
        assert requests[1].get_header('Private-token') == 'existing-test-credential'
        sleep.assert_called_once()
        del requests[2]
    else:
        sleep.assert_not_called()
    assert requests[0].full_url == REGISTRY+'/v2/'
    assert requests[3].full_url.startswith(PORTAL+'/gitlab/jwt/auth?')
    assert 'scope=repository%3Atenant%2Fproduct%2Frepo%3Apull' in requests[3].full_url
    assert requests[6].get_method() == requests[7].get_method() == 'DELETE'
    assert requests[6].full_url.endswith('sha256:'+'0'*64) and requests[6].get_header('Authorization') is None
    assert requests[7].get_header('Authorization') == 'Bearer ephemeral-test-bearer'


@pytest.mark.parametrize('status,identity', [(401, {}), (403, {}), (200, {'username':'wrong','is_admin':True})])
def test_startup_wait_never_retries_protected_auth_or_wrong_identity(status, identity):
    import io
    import boto3
    class Response(io.StringIO):
        def __init__(self, status, value, headers=None):
            super().__init__(json.dumps(value))
            self.status, self.headers = status, headers or {}
    challenge = Response(401, {}, {'Docker-Distribution-Api-Version':'registry/2.0',
        'WWW-Authenticate':'Bearer realm="'+PORTAL+'/gitlab/jwt/auth",service="container_registry"'})
    client = mock.Mock()
    client.get_secret_value.return_value = {'SecretString':'existing-test-credential'}
    with mock.patch.object(boto3,'client',return_value=client), mock.patch.object(registry,'response',side_effect=[challenge,Response(status,identity)]) as calls, mock.patch.object(registry.time,'sleep') as sleep:
        with pytest.raises(ValueError, match='Existing reconciler credential'):
            registry.verify(PORTAL,'test','us-east-1','tenant/product/repo',REGISTRY)
    assert calls.call_count == 2
    sleep.assert_not_called()


def test_startup_read_has_one_bounded_deadline_and_reports_safe_http_status():
    now = [0]
    unavailable = mock.Mock(status=502)
    def sleep(seconds):
        now[0] += seconds
    with mock.patch.object(registry.time,'monotonic',side_effect=lambda: now[0]), mock.patch.object(registry.time,'sleep',side_effect=sleep), mock.patch.object(registry,'response',return_value=unavailable) as calls:
        with pytest.raises(ValueError, match=r'timed out \(HTTP 502\)'):
            registry.ready_read(mock.Mock(),registry.urllib.request.Request(REGISTRY+'/v2/'),3)
    assert now[0] == 3
    assert [call.kwargs['timeout'] for call in calls.call_args_list] == [3,1]
    assert unavailable.close.call_count == 2


@pytest.mark.parametrize('reason', [ConnectionRefusedError(), ConnectionResetError(), TimeoutError()])
def test_startup_transport_recovery_repeats_only_the_same_read(reason):
    request = registry.urllib.request.Request(REGISTRY+'/v2/')
    ready = mock.Mock(status=401)
    with mock.patch.object(registry,'response',side_effect=[registry.urllib.error.URLError(reason),ready]) as calls, mock.patch.object(registry.time,'sleep') as sleep:
        assert registry.ready_read(mock.Mock(),request,registry.time.monotonic()+10) is ready
    assert calls.call_count == 2 and all(call.args[1] is request for call in calls.call_args_list)
    sleep.assert_called_once()


def test_startup_wait_rejects_other_transport_failures_and_all_write_retries():
    error = registry.urllib.error.URLError('untrusted certificate')
    with mock.patch.object(registry,'response',side_effect=error) as calls, mock.patch.object(registry.time,'sleep') as sleep:
        with pytest.raises(registry.urllib.error.URLError):
            registry.ready_read(mock.Mock(),registry.urllib.request.Request(REGISTRY+'/v2/'),registry.time.monotonic()+10)
        calls.assert_called_once()
        with pytest.raises(ValueError,match='only repeat reads'):
            registry.ready_read(mock.Mock(),registry.urllib.request.Request(REGISTRY+'/v2/',method='DELETE'),registry.time.monotonic()+10)
        calls.assert_called_once()
        sleep.assert_not_called()
