import { chmodSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { generateKeyPairSync } from 'node:crypto';
import { currentCrewHostAuthority } from './crew-host-trusted';
import { invokeCrewHostModel } from './crew-host-model-route';

const key = generateKeyPairSync('ed25519').publicKey.export({ type: 'spki', format: 'pem' }).toString();
let directory: string;
beforeEach(() => { directory = mkdtempSync(join(tmpdir(), 'host-renewal-')); chmodSync(directory, 0o700); });
afterEach(() => rmSync(directory, { recursive: true, force: true }));

function fixture() {
  const original = { run_id: '11111111-2222-4333-8444-555555555555', tenant_id: 'org', user_id: 'owner',
    box_id: 'box', instance_ref: 'i-example', private_ip: '10.0.0.1', profile_revision: 'r1',
    restore_manifest_version: 0, lease_generation: 2, lease_expires_at: 1800001800,
    gateway_fingerprint: 'a'.repeat(64), verification_keys: { key } };
  const authority = join(directory, 'crew-host.json'), ready = join(directory, 'crew-ready'), profile = join(directory, 'profile.json');
  for (const [path, value] of [[authority, original], [ready, original], [profile, { revision: 'r1' }]] as const) {
    writeFileSync(path, JSON.stringify(value), { mode: 0o600 });
  }
  const renewal = { run_id: original.run_id, tenant_id: original.tenant_id, user_id: original.user_id,
    box_id: original.box_id, instance_ref: original.instance_ref, lease_generation: original.lease_generation,
    base_lease_expires_at: original.lease_expires_at, lease_expires_at: original.lease_expires_at + 3600,
    renewal_id: '22222222-2222-4222-8222-222222222222' };
  const writeRenewal = (value: unknown) => writeFileSync(join(directory, 'crew-lease-renewal.json'), JSON.stringify(value), { mode: 0o600 });
  const read = (now = original.lease_expires_at + 30) => currentCrewHostAuthority(authority, ready, profile, now, process.getuid!());
  return { original, authority, renewal, writeRenewal, read };
}

test('trusted same-run extension keeps the same host identity past the original 30-minute receipt', () => {
  const { original, authority, renewal, writeRenewal, read } = fixture();
  const bytes = readFileSync(authority);
  expect(() => read()).toThrow('stale');
  writeRenewal(renewal);
  expect(read()).toMatchObject({ runId: original.run_id, tenantId: original.tenant_id, userId: original.user_id, generation: 2 });
  expect(readFileSync(authority)).toEqual(bytes);
  expect(() => read(renewal.lease_expires_at)).toThrow('stale');
});

test.each(['run_id', 'tenant_id', 'user_id', 'box_id', 'instance_ref', 'lease_generation', 'base_lease_expires_at'] as const)(
  'another %s cannot extend this host, and does not disrupt a still-valid new base', field => {
    const { original, renewal, writeRenewal, read } = fixture();
    const changed = field === 'run_id' ? '99999999-2222-4333-8444-555555555555' : typeof renewal[field] === 'number' ? 1 : 'foreign';
    writeRenewal({ ...renewal, [field]: changed });
    expect(() => read()).toThrow('stale');
    expect(read(original.lease_expires_at - 1).runId).toBe(original.run_id);
  });

test('unsafe and malformed renewal receipts remain fenced', () => {
  const { renewal, writeRenewal, read } = fixture();
  writeRenewal({ ...renewal, lease_expires_at: 'forever' });
  expect(() => read()).toThrow();
  writeRenewal(renewal);
  const path = join(directory, 'crew-lease-renewal.json');
  chmodSync(path, 0o666);
  expect(() => read()).toThrow('untrusted');
  rmSync(path);
  symlinkSync(join(directory, 'crew-host.json'), path);
  expect(() => read()).toThrow();
});

test('the same model supervisor can refresh its managed token and invoke after the original lease expires', async () => {
  const { original, renewal, writeRenewal, read } = fixture();
  const send = jest.fn<ReturnType<typeof fetch>, Parameters<typeof fetch>>(async url => String(url).endsWith('/model-token/refresh')
    ? new Response(null, { status: 204 }) : new Response(JSON.stringify({ content: [{ type: 'text', text: 'continued' }] }), { status: 200 }));
  const route = { gatewayUrl: 'https://exampleapi.execute-api.us-east-1.amazonaws.com/dev', region: 'us-east-1',
    modelId: 'example.model', runId: original.run_id, currentRun: () => read().runId,
    credentials: async () => ({ accessKeyId: 'TEST', secretAccessKey: 'synthetic-secret', sessionToken: 'synthetic-session' }),
    modelToken: async () => 'renewed.signature', send };
  await expect(invokeCrewHostModel(route, {})).rejects.toThrow();
  expect(send).not.toHaveBeenCalled();
  writeRenewal(renewal);
  await expect(invokeCrewHostModel(route, {})).resolves.toMatchObject({ content: [{ type: 'text', text: 'continued' }] });
  expect(send.mock.calls[0][1]?.body).toBe('{}');
  const call = send.mock.calls.find(([url]) => String(url).includes('/agent/model/'));
  expect((call?.[1]?.headers as Record<string, string>)['x-agent-runid']).toBe(original.run_id);
  expect((call?.[1]?.headers as Record<string, string>)['x-adp-crew-model-token']).toBe('renewed.signature');
  // Let the existing non-blocking completion mark settle before retiring fixture files.
  await new Promise(resolve => setTimeout(resolve, 20));
});
