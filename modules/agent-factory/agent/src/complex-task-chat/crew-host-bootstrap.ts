import { spawnSync } from 'node:child_process';
import { chmodSync, chownSync, constants, closeSync, fchownSync, fstatSync, lstatSync, openSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { defaultProvider } from '@aws-sdk/credential-provider-node';
import { CREW_MODEL_SHA256, renderCrewConfig } from './crew-kirocrew';
import { crewGatewayEndpoint, discoverCrewHostRestore, isFreshCrewHostScope, readCrewInstanceId,
  withCrewHostRestoreGrant, type HostRestoreGrant, type HostRestoreScope } from './crew-host-bootstrap-client';
import { readTrustedJson } from './crew-host-entrypoint';

const ROOT = '/run/adp';
const PROFILE = '/opt/adp/crew/current/profile.json';
const MODEL = '/opt/adp/crew/current/models/qwen3-embedding-0.6b-q8_0.gguf';
const DEFAULT_AGENT = '/opt/adp/crew/current/default-agent.json';
const IMAGE = '/opt/adp/crew/current/host/crew-host-bootstrap.js';

function trustedDirectory(path: string, uid: number): void {
  const info = lstatSync(path);
  if (!info.isDirectory() || info.uid !== uid || (info.mode & 0o022) !== 0) {
    throw new Error('Untrusted Crew host directory');
  }
}

function publish(path: string, value: string, uid: number, groupId: number): void {
  trustedDirectory(join(path, '..'), uid);
  const handle = openSync(path, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL | constants.O_NOFOLLOW, 0o600);
  try {
    const created = fstatSync(handle);
    if (created.uid !== uid || created.gid !== groupId) fchownSync(handle, uid, groupId);
    writeFileSync(handle, value);
    const info = fstatSync(handle);
    if (info.uid !== uid || info.gid !== groupId || (info.mode & 0o027) !== 0) {
      throw new Error('Untrusted Crew host publication');
    }
  } finally { closeSync(handle); }
  chmodSync(path, 0o640);
}

export function publishCrewHostScope(scope: HostRestoreScope, gatewayExecuteArn: string, modelId: string,
  profileRevision: string, root = ROOT, uid = 0): void {
  crewGatewayEndpoint(gatewayExecuteArn);
  if (!/^[A-Za-z0-9_.:-]{1,256}$/.test(modelId) || !profileRevision || scope.lease_expires_at <= Date.now() / 1000) {
    throw new Error('Crew host profile unavailable');
  }
  trustedDirectory(root, uid);
  trustedDirectory(join(root, 'crew-host'), uid);
  const key = lstatSync(join(root, 'crew-host', 'server.key'));
  if (!key.isFile() || key.uid !== uid || (key.mode & 0o027) !== 0) {
    throw new Error('Crew host certificate unavailable');
  }
  const rootInfo = lstatSync(root);
  if (rootInfo.gid !== key.gid) chownSync(root, uid, key.gid);
  chmodSync(root, 0o750);
  const authority = {
    run_id: scope.run_id, tenant_id: scope.tenant_id, user_id: scope.user_id, box_id: scope.box_id,
    instance_ref: scope.instance_ref, private_ip: scope.private_ip, profile_revision: profileRevision,
    restore_manifest_version: scope.restore_manifest_version, lease_generation: scope.lease_generation,
    lease_expires_at: scope.lease_expires_at, gateway_fingerprint: scope.gateway_fingerprint,
    verification_keys: scope.verification_keys,
  };
  publish(join(root, 'crew-host', 'client-ca.pem'), scope.client_certificate, uid, key.gid);
  publish(join(root, 'crew-host.json'), JSON.stringify(authority), uid, key.gid);
  publish(join(root, 'crew-model.json'), JSON.stringify({ run_id: scope.run_id,
    lease_generation: scope.lease_generation, gateway_execute_arn: gatewayExecuteArn, model_id: modelId }), uid, key.gid);
}

export async function bootstrapCrewHost(gatewayExecuteArn: string, modelId: string, options: {
  credentials?: ReturnType<typeof defaultProvider>; send?: typeof fetch; currentInstance?: () => Promise<string>;
  profile?: () => string; publish?: typeof publishCrewHostScope;
  restore?: (payload: unknown) => void;
} = {}): Promise<void> {
  const transport = { gatewayExecuteArn, credentials: options.credentials ?? defaultProvider(), send: options.send };
  const scope = await discoverCrewHostRestore({ ...transport, currentInstance: options.currentInstance ?? readCrewInstanceId });
  const profile = options.profile?.() ?? readTrustedJson(PROFILE, 0).revision as string;
  (options.publish ?? publishCrewHostScope)(scope, gatewayExecuteArn, modelId, profile);
  const restore = (grant: HostRestoreGrant | null) => {
    const payload = { scope: {
      run_id: scope.run_id, tenant_id: scope.tenant_id, user_id: scope.user_id,
      box_id: scope.box_id, instance_ref: scope.instance_ref, private_ip: scope.private_ip,
      profile_revision: profile, lease_generation: scope.lease_generation,
      restore_manifest_version: scope.restore_manifest_version, checkpoint_id: scope.checkpoint_id,
      manifest_sha256: scope.manifest_sha256,
    }, grant, model_id: modelId };
    if (options.restore) return options.restore(payload);
    const result = spawnSync('python3', ['/opt/adp/crew/restore_crew_host.py'], {
      input: JSON.stringify(payload), encoding: 'utf8', timeout: 180_000, maxBuffer: 2048,
    });
    if (result.status !== 0 || result.error) throw new Error('Crew host verified restore failed');
  };
  // A first host (#8171) has no checkpoint to pin: no grant is requested and the restorer
  // initialises an empty, owner-scoped Crew home under the same scoped receipts.
  if (isFreshCrewHostScope(scope)) { restore(null); return; }
  await withCrewHostRestoreGrant(transport, scope, async grant => { restore(grant); });
}

async function main() {
  if (process.argv[2] === '--configure' && process.argv.length === 4 && process.getuid?.() !== 0) {
    await renderCrewConfig('/mnt/crew', process.argv[3], MODEL, CREW_MODEL_SHA256, DEFAULT_AGENT);
    return;
  }
  if (process.getuid?.() !== 0 || process.argv.length !== 6 || process.argv[2] !== '--gateway-arn' ||
      process.argv[4] !== '--model-id') throw new Error('Crew host bootstrap requires root and approved inputs');
  await bootstrapCrewHost(process.argv[3], process.argv[5]);
  process.stdout.write('crew-bootstrap-ok\n');
}

if (require.main === module) {
  main().catch(error => {
    process.stderr.write(`Crew host bootstrap refused: ${error instanceof Error ? error.constructor.name : 'Error'}\n`);
    process.exitCode = 1;
  });
}
