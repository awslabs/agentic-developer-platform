import { Hash } from '@smithy/hash-node';
import { SignatureV4 } from '@smithy/signature-v4';

type Credentials = { accessKeyId: string; secretAccessKey: string; sessionToken?: string };

export class CrewHostModelRouteError extends Error {
  constructor(readonly status: number) { super(`Crew host model route refused (${status})`); }
}

export async function invokeCrewHostModel(options: {
  gatewayUrl: string; region: string; modelId: string; runId: string;
  currentRun: () => string;
  credentials: () => Promise<Credentials>;
  modelToken: () => Promise<string>;
  send?: typeof fetch;
}, body: unknown): Promise<unknown> {
  const url = new URL(options.gatewayUrl);
  if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash || url.port ||
      !/^[a-z0-9-]+$/.test(options.region) ||
      !new RegExp(`^[a-z0-9]+\\.execute-api\\.${options.region}\\.amazonaws\\.com$`).test(url.hostname) ||
      !/^\/[A-Za-z0-9_-]+\/?$/.test(url.pathname) ||
      !/^[A-Za-z0-9_.:-]{1,256}$/.test(options.modelId) ||
      !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(options.runId) ||
      options.currentRun() !== options.runId) {
    throw new Error('Approved Crew host model route unavailable');
  }
  const credentials = await options.credentials();
  if (!credentials.sessionToken || options.currentRun() !== options.runId) {
    throw new Error('Current Crew host identity unavailable');
  }
  const signer = new SignatureV4({ credentials, region: options.region, service: 'execute-api',
    sha256: Hash.bind(null, 'sha256') });
  const refreshPath = `${url.pathname.replace(/\/$/, '')}/agent/crew/model-token/refresh`;
  const refreshBody = '{}';
  const refresh = await signer.sign({ method: 'POST', protocol: 'https:', hostname: url.hostname,
    path: refreshPath, body: refreshBody,
    headers: { host: url.hostname, 'content-type': 'application/json', 'x-agent-runid': options.runId } });
  if (options.currentRun() !== options.runId) throw new Error('Crew host run was fenced');
  const delivered = await (options.send ?? fetch)(`${url.origin}${refreshPath}`, {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(15_000), headers: refresh.headers, body: refreshBody,
  });
  await delivered.body?.cancel();
  if (delivered.status !== 204) throw new CrewHostModelRouteError(delivered.status);
  if (options.currentRun() !== options.runId) throw new Error('Crew host run was fenced');
  const readToken = async () => {
    const token = await options.modelToken();
    if (!token || !/^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(token) || options.currentRun() !== options.runId) {
      throw new Error('Current Crew host identity unavailable');
    }
    return token;
  };
  const activity = async (busy: boolean) => {
    const freshCredentials = await options.credentials();
    if (!freshCredentials.sessionToken || options.currentRun() !== options.runId) {
      throw new Error('Current Crew host identity unavailable');
    }
    const activitySigner = new SignatureV4({ credentials: freshCredentials, region: options.region, service: 'execute-api',
      sha256: Hash.bind(null, 'sha256') });
    const payload = JSON.stringify({ busy, consolidation_complete: false });
    const signedActivity = await activitySigner.sign({ method: 'POST', protocol: 'https:', hostname: url.hostname,
      path: refreshPath, body: payload,
      headers: { host: url.hostname, 'content-type': 'application/json', 'x-agent-runid': options.runId,
        'x-adp-crew-model-token': await readToken() } });
    if (options.currentRun() !== options.runId) throw new Error('Crew host run was fenced');
    const reply = await (options.send ?? fetch)(`${url.origin}${refreshPath}`, {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(15_000), headers: signedActivity.headers, body: payload,
    });
    await reply.body?.cancel();
    if (reply.status !== 204) throw new CrewHostModelRouteError(reply.status);
    if (options.currentRun() !== options.runId) throw new Error('Crew host run was fenced');
  };
  await activity(true);
  const modelToken = await readToken();
  const path = `${url.pathname.replace(/\/$/, '')}/agent/model/${encodeURIComponent(options.modelId)}/invoke`;
  const payload = JSON.stringify(body);
  const signed = await signer.sign({
    method: 'POST', protocol: 'https:', hostname: url.hostname, path, body: payload,
    headers: { host: url.hostname, 'content-type': 'application/json', 'x-agent-runid': options.runId, 'x-adp-crew-model-token': modelToken },
  });
  if (options.currentRun() !== options.runId) throw new Error('Crew host run was fenced');
  const stopped = new AbortController();
  let completed = false;
  let heartbeatFailure: unknown;
  let heartbeatInFlight: Promise<void> | undefined;
  const keepAlive = setInterval(() => {
    if (heartbeatInFlight) return;
    heartbeatInFlight = (async () => {
      const renewedCredentials = await options.credentials();
      if (!renewedCredentials.sessionToken || options.currentRun() !== options.runId) {
        throw new Error('Current Crew host identity unavailable');
      }
      const renewedSigner = new SignatureV4({ credentials: renewedCredentials, region: options.region,
        service: 'execute-api', sha256: Hash.bind(null, 'sha256') });
      const refreshAgain = await renewedSigner.sign({ method: 'POST', protocol: 'https:', hostname: url.hostname,
        path: refreshPath, body: refreshBody,
        headers: { host: url.hostname, 'content-type': 'application/json', 'x-agent-runid': options.runId } });
      if (options.currentRun() !== options.runId) throw new Error('Crew host run was fenced');
      const renewed = await (options.send ?? fetch)(`${url.origin}${refreshPath}`, {
        method: 'POST', redirect: 'error', signal: AbortSignal.timeout(15_000), headers: refreshAgain.headers, body: refreshBody,
      });
      await renewed.body?.cancel();
      if (renewed.status !== 204) throw new CrewHostModelRouteError(renewed.status);
      await activity(true);
    })().catch(error => { heartbeatFailure = error; stopped.abort(); }).finally(() => { heartbeatInFlight = undefined; });
  }, 30_000);
  try {
    const response = await (options.send ?? fetch)(`${url.origin}${path}`, {
      method: 'POST', redirect: 'error', signal: AbortSignal.any([AbortSignal.timeout(3_660_000), stopped.signal]),
      headers: signed.headers, body: payload,
    });
    if (heartbeatFailure) {
      await response.body?.cancel();
      throw heartbeatFailure;
    }
    if (!response.ok) {
      await response.body?.cancel();
      throw new CrewHostModelRouteError(response.status);
    }
    if (options.currentRun() !== options.runId) {
      await response.body?.cancel();
      throw new Error('Crew host run was fenced');
    }
    const reply = await response.json();
    completed = true;
    return reply;
  } catch (error) {
    throw heartbeatFailure ?? error;
  } finally {
    clearInterval(keepAlive);
    await heartbeatInFlight;
    if (heartbeatFailure) throw heartbeatFailure;
    if (completed && options.currentRun() === options.runId) await activity(false);
  }
}
