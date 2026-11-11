"""Enable GitLab flow intake after verified gateway and worker releases.

Only the tick's named environment keys and the Terraform-owned rollout parameter
change. A normal gateway release subsequently renders the parameter into its
pods. This stage neither accepts a flow nor publishes code. Reconcile the runtime
readback into the original gateway backend with retained inputs afterwards.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def desired_environment(before, environment, *, automation_registry=False):
    require(all(before.get(k) == 'true' for k in (
        'AGENT_AUTHORITY_ENABLED', 'ADP_WORK_CLAIMS_ENABLED', 'ADP_PRODUCT_STORY_DISPATCH_ENABLED',
    )), 'Protected Product dispatch must already be enabled')
    require(before.get('ADP_GITLAB_FLOW_ENABLED', 'false') in ('true', 'false'), 'Invalid GitLab rollout setting')
    if automation_registry:
        require(before.get('ADP_GITLAB_FLOW_ENABLED') == 'true' and before.get('FEATURE_GITLAB_ENABLED') == 'true',
                'GitLab flow must already be enabled before registry configuration')
        after = {**before, 'ADP_GITLAB_AUTOMATION_TABLE': f'adp-{environment}-gitlab-automation'}
        require(sum(len(k.encode()) + len(v.encode()) for k, v in after.items()) <= 4096, 'Lambda environment exceeds its limit')
        return after
    # Scheduled admission reuses the same Product-home check as native agents.
    after = {**before, 'ADP_GITLAB_FLOW_ENABLED': 'true', 'FEATURE_GITLAB_ENABLED': 'true',
             'ADP_MODEL_ROOT_BINDINGS_PARAMETER': f'/adp/{environment}/gateway/model-root-bindings'}
    # Retired repository fallback; current flow authority uses accepted bindings.
    after.pop('BG_ORCH_DISPATCH_REPO', None)
    require(sum(len(k.encode()) + len(v.encode()) for k, v in after.items()) <= 4096, 'Lambda environment exceeds its limit')
    return after


class Configuration:
    def __init__(self, args):
        self.args = args
        self.phase = 'preflight'
        self.function = f'arn:aws:lambda:{args.region}:{args.account}:function:adp-{args.environment}-orchestration-tick'
        self.prefix = f'/adp/{args.environment}'

    def command(self, argv, timeout=60):
        result = subprocess.run(argv, text=True, capture_output=True, timeout=timeout)
        if result.returncode:
            code = re.search(r'An error occurred \(([A-Za-z0-9]+)\)', result.stderr)
            reason = code[1] if code else 'command_failed'
            # Provider output and the complete environment are never published.
            raise ValueError(f'{argv[0]} {argv[1]} {argv[2]}: {reason}')
        return json.loads(result.stdout)

    def aws(self, *argv):
        return self.command(['aws', *argv, '--region', self.args.region, '--output', 'json'])

    def parameter(self, suffix):
        return self.aws('ssm', 'get-parameter', '--name', self.prefix + suffix)['Parameter']

    def release(self, identifier, revision, workflow, job):
        base = f'repos/{self.args.repository}/actions/runs/{identifier}'
        run = self.command(['gh', 'api', base])
        require(run.get('head_sha') == revision and run.get('head_branch') == 'main'
                and run.get('path') == '.github/workflows/' + workflow
                and run.get('status') == 'completed' and run.get('conclusion') == 'success'
                and run.get('event') in ('push', 'workflow_dispatch'), 'Reviewed source release is not successful')
        jobs = self.command(['gh', 'api', base + '/jobs?per_page=100'])
        require(jobs.get('total_count', 101) <= 100, 'Release job listing is incomplete')
        matches = [j for j in jobs['jobs'] if j.get('name') == job]
        require(len(matches) == 1 and matches[0].get('conclusion') == 'success', 'Real deployment job did not succeed')

    def image(self, repository, revision):
        rows = self.aws('ecr', 'describe-images', '--repository-name', repository,
                        '--image-ids', 'imageTag=' + revision)['imageDetails']
        require(len(rows) == 1 and re.fullmatch(r'sha256:[0-9a-f]{64}', rows[0].get('imageDigest', '')), 'Release image is unavailable')
        return f'{self.args.account}.dkr.ecr.{self.args.region}.amazonaws.com/{repository}@{rows[0]["imageDigest"]}'

    def ready_function(self, expected_image):
        value = self.aws('lambda', 'get-function', '--function-name', self.function)
        configuration = value['Configuration']
        require(configuration.get('FunctionArn') == self.function and configuration.get('State') == 'Active'
                and configuration.get('LastUpdateStatus') == 'Successful'
                and value['Code'].get('ResolvedImageUri') == expected_image, 'Tick does not match the ready gateway release')
        return configuration

    def run(self):
        args = self.args
        identity = self.aws('sts', 'get-caller-identity')
        require(identity['Account'] == args.account, 'AWS account differs from reviewed target')
        if args.execute:
            expected = f'arn:aws:sts::{args.account}:assumed-role/adp-{args.environment}-gitlab-flow-trusted-deployment/'
            require(identity['Arn'].startswith(expected), 'Execution requires the protected GitLab flow configuration role')
        self.release(args.gateway_run, args.gateway_revision, 'gateway-deploy.yml', 'Build and Deploy Backend')
        self.release(args.worker_run, args.worker_revision, 'agent-worker-image.yml', 'Roll out Agent Runtime Image')
        gateway_image = self.image('adp-gateway', args.gateway_revision)
        worker_image = self.image('adp-agent-runtime', args.worker_revision)
        worker = self.parameter('/webhook-ingress/deployed-worker-image')
        require(json.loads(worker['Value']) == {'revision': args.worker_revision, 'image': worker_image}, 'Deployed worker receipt changed')
        registry = json.loads(self.parameter('/gateway/model-root-bindings')['Value'])
        require(isinstance(registry, list) and any(r.get('source') == 'gitlab' and r.get('product_id') and r.get('adp_project_id')
                                                for r in registry if isinstance(r, dict)), 'No registered GitLab Product project')
        flag = self.parameter('/gateway/gitlab-flow-enabled')
        require(flag['Type'] == 'String' and flag['Value'] in ('true', 'false'), 'Invalid Terraform-owned rollout parameter')
        if args.automation_registry:
            require(flag['Value'] == 'true', 'GitLab rollout parameter must already be enabled before registry configuration')
        before = self.ready_function(gateway_image)
        old = before['Environment']['Variables']
        require(digest(old) == args.expected_tick_environment_sha256, 'Tick environment changed since review')
        desired = desired_environment(old, args.environment, automation_registry=args.automation_registry)
        result = {'account': args.account, 'principal': identity['Arn'], 'gateway_image': gateway_image, 'worker_image': worker_image,
                  'before_environment_sha256': digest(old), 'after_environment_sha256': digest(desired),
                  'parameter_before': flag['Value'], 'parameter_after': 'true', 'executed': False,
                  'changed_keys': sorted(k for k in old.keys() | desired.keys() if old.get(k) != desired.get(k)),
                  'next_gate': ('normal gateway release, matching readiness, then separate native flow acceptance'
                                if flag['Value'] == 'false' else 'matching readiness, then native flow execution')}
        if not args.execute:
            return result
        self.phase = 'tick_configuration'
        # The complete environment remains private. RevisionId fences concurrent
        # Lambda writers; no role, code, network or other configuration is sent.
        if old != desired:
            with tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / 'configuration.json'
                path.write_text(json.dumps({'FunctionName': self.function, 'RevisionId': before['RevisionId'],
                                            'Environment': {'Variables': desired}}))
                path.chmod(0o600)
                self.aws('lambda', 'update-function-configuration', '--cli-input-json', 'file://' + str(path))
            for _ in range(90):
                observed = self.aws('lambda', 'get-function-configuration', '--function-name', self.function)
                if observed.get('LastUpdateStatus') != 'InProgress':
                    break
                time.sleep(2)
        after = self.ready_function(gateway_image)
        require(after['Environment']['Variables'] == desired and after['Role'] == before['Role'], 'Tick configuration verification failed')
        self.phase = 'rollout_parameter'
        fresh_flag = self.parameter('/gateway/gitlab-flow-enabled')
        require((fresh_flag['Version'], fresh_flag['Value']) == (flag['Version'], flag['Value']), 'Rollout parameter changed during maintenance')
        require(self.parameter('/webhook-ingress/deployed-worker-image') == worker, 'Worker release changed during maintenance')
        if fresh_flag['Value'] != 'true':
            self.aws('ssm', 'put-parameter', '--name', self.prefix + '/gateway/gitlab-flow-enabled',
                     '--type', 'String', '--value', 'true', '--overwrite')
        require(self.parameter('/gateway/gitlab-flow-enabled')['Value'] == 'true', 'Rollout parameter readback failed')
        return {**result, 'executed': True, 'tick_configuration_verified': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('account', 'region', 'environment', 'repository', 'gateway-revision', 'worker-revision', 'expected-tick-environment-sha256'):
        parser.add_argument('--' + name, required=True)
    for name in ('gateway-run', 'worker-run'):
        parser.add_argument('--' + name, type=int, required=True)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--automation-registry', action='store_true',
                        help='Configure Product-managed repository discovery on an already enabled GitLab flow')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    require(re.fullmatch(r'[0-9]{12}', args.account), 'Invalid account')
    require(re.fullmatch(r'[a-z][a-z0-9-]{0,23}', args.environment), 'Invalid environment')
    require(re.fullmatch(r'[a-z]{2}-[a-z]+-[0-9]', args.region), 'Invalid region')
    require(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', args.repository), 'Invalid repository')
    require(all(re.fullmatch(r'[0-9a-f]{40}', v) for v in (args.gateway_revision, args.worker_revision)), 'Invalid source revision')
    require(re.fullmatch(r'[0-9a-f]{64}', args.expected_tick_environment_sha256), 'Invalid reviewed configuration hash')
    require(args.gateway_run > 0 and args.worker_run > 0, 'Invalid release run')
    os.umask(0o077)
    configuration = Configuration(args)
    try:
        result = configuration.run()
    except Exception as error:
        result = {'status': 'failed', 'phase': configuration.phase,
                  'reason': str(error) if isinstance(error, ValueError) else type(error).__name__,
                  'reconcile_before_retry': True}
        args.output.write_text(json.dumps(result, indent=2) + '\n')
        raise SystemExit(json.dumps(result)) from None
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
