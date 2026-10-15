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
  const path = `${url.pathname.replace(/\/$/, '')}/agent/model/${encodeURIComponent(options.modelId)}/invoke`;
  const payload = JSON.stringify(body);
  const signed = await new SignatureV4({ credentials, region: options.region, service: 'execute-api',
    sha256: Hash.bind(null, 'sha256') }).sign({
    method: 'POST', protocol: 'https:', hostname: url.hostname, path, body: payload,
    headers: { host: url.hostname, 'content-type': 'application/json', 'x-agent-runid': options.runId },
  });
  if (options.currentRun() !== options.runId) throw new Error('Crew host run was fenced');
  const response = await (options.send ?? fetch)(`${url.origin}${path}`, {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(3_660_000),
    headers: signed.headers, body: payload,
  });
  if (!response.ok) {
    await response.body?.cancel();
    throw new CrewHostModelRouteError(response.status);
  }
  if (options.currentRun() !== options.runId) {
    await response.body?.cancel();
    throw new Error('Crew host run was fenced');
  }
  return response.json();
}
