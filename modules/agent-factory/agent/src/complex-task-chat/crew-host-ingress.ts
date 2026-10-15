import { createHash, timingSafeEqual } from 'node:crypto';
import { request as requestLocal, type IncomingMessage } from 'node:http';
import { createServer as createHttpsServer, type ServerOptions } from 'node:https';
import { isIPv4, Socket } from 'node:net';
import type { TLSSocket } from 'node:tls';
import { createCrewDashboardCustody, mintCrewLink, type CrewCustodyClient } from './crew-dashboard-custody';

export function createCrewHostIngress(options: {
  privateIP: string; certificate: Buffer; key: Buffer; gatewayCA: Buffer; gatewayFingerprint: string; isCurrent: () => boolean;
  dashboardPort?: number; custodyPort?: number;
}) {
  if (!isIPv4(options.privateIP) || !/^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)/.test(options.privateIP) ||
      !options.certificate.length || !options.key.length || !options.gatewayCA.length ||
      !/^[0-9a-f]{64}$/.test(options.gatewayFingerprint) || typeof options.isCurrent !== 'function') {
    throw new Error('Crew ingress requires a private host and gateway mTLS');
  }
  const dashboardPort = options.dashboardPort ?? 5476;
  const custodyPort = options.custodyPort ?? 5477;
  const tls: ServerOptions = { cert: options.certificate, key: options.key, ca: options.gatewayCA,
    requestCert: true, rejectUnauthorized: true, minVersion: 'TLSv1.2' };
  const expectedFingerprint = Buffer.from(options.gatewayFingerprint, 'hex');
  const authorized = (socket: TLSSocket) => {
    const certificate = socket.getPeerCertificate(true).raw;
    return socket.authorized && certificate && timingSafeEqual(
      createHash('sha256').update(certificate).digest(), expectedFingerprint);
  };
  const validPath = (request: IncomingMessage) => typeof request.url === 'string' &&
    request.url.startsWith('/') && !request.url.startsWith('//') && !/[\r\n\\]/.test(request.url);
  const server = createHttpsServer(tls, (incoming, reply) => {
    if (!authorized(incoming.socket as TLSSocket) || !options.isCurrent() || !validPath(incoming)) {
      reply.writeHead(403).end();
      return;
    }
    const mint = incoming.url === '/mint';
    if (incoming.url?.startsWith('/mint') && !mint) {
      reply.writeHead(404).end();
      return;
    }
    if (mint && incoming.method !== 'POST') {
      reply.writeHead(405).end();
      return;
    }
    const upstream = requestLocal({ host: '127.0.0.1', port: mint ? custodyPort : dashboardPort,
      path: incoming.url, method: incoming.method, headers: incoming.headers }, response => {
      reply.writeHead(response.statusCode ?? 502, response.headers);
      response.pipe(reply);
    });
    upstream.on('error', () => { if (!reply.headersSent) reply.writeHead(502); reply.end(); });
    incoming.pipe(upstream);
  });
  server.on('upgrade', (incoming, socket, head) => {
    if (!authorized(incoming.socket as TLSSocket) || !options.isCurrent() || !validPath(incoming) || incoming.url === '/mint') {
      socket.destroy();
      return;
    }
    const upstream = new Socket();
    upstream.once('error', () => socket.destroy());
    socket.once('error', () => upstream.destroy());
    upstream.connect(dashboardPort, '127.0.0.1', () => {
      upstream.write(`${incoming.method} ${incoming.url} HTTP/${incoming.httpVersion}\r\n`);
      for (let index = 0; index < incoming.rawHeaders.length; index += 2) {
        upstream.write(`${incoming.rawHeaders[index]}: ${incoming.rawHeaders[index + 1]}\r\n`);
      }
      upstream.write('\r\n');
      if (head.length) upstream.write(head);
      socket.pipe(upstream).pipe(socket);
    });
  });
  server.requestTimeout = 5_000;
  return {
    listen: (port = 8443, host = options.privateIP) => new Promise<void>((resolve, reject) => {
      server.once('error', reject);
      server.listen(port, host, () => { server.off('error', reject); resolve(); });
    }),
    close: () => new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve())),
    address: () => server.address(),
  };
}

export async function startCrewHostDashboard(
  client: CrewCustodyClient, runId: string,
  options: { privateIP: string; certificate: Buffer; key: Buffer; gatewayCA: Buffer;
    gatewayFingerprint: string; isCurrent: () => boolean; dashboardPort?: number; listenPort?: number },
  mint: (home: string) => Promise<string> = home => mintCrewLink(home, undefined, 'host'),
  bind: (ingress: ReturnType<typeof createCrewHostIngress>, port: number) => Promise<void> =
    (ingress, port) => ingress.listen(port),
  now: () => number = Date.now,
) {
  const custody = createCrewDashboardCustody(client, runId, options.privateIP, '/mnt/crew', mint, now);
  await custody.listen(0, '127.0.0.1');
  try {
    const ingress = createCrewHostIngress({ ...options, custodyPort: (custody.address() as { port: number }).port });
    await bind(ingress, options.listenPort ?? 8443);
    return { address: ingress.address, close: async () => { await ingress.close(); await custody.close(); } };
  } catch (error) {
    await custody.close();
    throw error;
  }
}
