import { randomBytes } from 'node:crypto';
import { createServer, IncomingMessage, ServerResponse } from 'node:http';
import { AddressInfo } from 'node:net';
import { z } from 'zod';
import { ChatDataClient, ChatDataError } from './gateway/chat-data-client';
import { ChatModelRequest, DEFAULT_MODEL_REQUEST_LIMITS, ModelRequestLimits, SystemBlock, buildModelRequestSchema, cacheHint, modelOutputBlock, modelRequestSchema } from './gateway/chat-model-contract';

function stripCacheHint(block: unknown): unknown {
  if (typeof block !== 'object' || block === null || !('cache_control' in block)) return block;
  const { cache_control, ...content } = block;
  return cacheHint.safeParse(cache_control).success ? content : block;
}

const systemText = z.object({ type: z.literal('text'), text: z.string(), cache_control: cacheHint.optional() }).strict();
const systemSchema = z.union([z.string(), z.array(systemText)]);
function buildSdkRequestSchema(limits: ModelRequestLimits) {
  // The sandbox strips validated cache hints before the strict contract check; a Dev Box host keeps
  // them so Bedrock serves Claude Code's ~115k-token prefix from cache (contract `cacheMarkers`).
  const normalize = limits.cacheMarkers ? (block: unknown) => block : stripCacheHint;
  const marked = <T extends z.ZodObject>(schema: T) => limits.cacheMarkers ? schema.extend({ cache_control: cacheHint.optional() }).strict() : schema;
  const sdkToolResult = marked(z.object({ type: z.literal('tool_result'), tool_use_id: z.string().min(1).max(200),
    content: z.union([z.string(), z.array(systemText).min(1).max(limits.blocks)]), is_error: z.boolean().optional() }).strict());
  const sdkBlock = limits.cacheMarkers
    ? z.union([...modelOutputBlock.options.map(option => marked(option)), sdkToolResult])
    : z.union([modelOutputBlock, sdkToolResult]);
  const sdkMessage = z.union([
    z.object({ role: z.enum(['user', 'assistant']), content: z.union([z.string().min(1).max(limits.contentChars),
      z.array(z.preprocess(normalize, sdkBlock)).min(1).max(limits.blocks)]) }).strict(),
    z.object({ role: z.literal('system'), content: systemSchema }).strict()]);
  const toolSchema = buildModelRequestSchema(limits).shape.tools.unwrap().element;
  return z.object({
    model: z.string().min(1).max(256),
    messages: z.array(sdkMessage).min(1).max(limits.messages),
    system: systemSchema.optional(),
    max_tokens: z.number().int().min(1).max(64_000),
    tools: z.array(z.preprocess(normalize, toolSchema)).max(limits.tools).optional(),
    stream: z.boolean().optional(),
    temperature: z.number().min(0).max(1).optional(),
    metadata: z.object({ user_id: z.string().max(256).optional() }).strict().optional(),
    // Claude Code 2.1.296 sends `{ type: 'adaptive', display: 'updates' }` on every turn (#8223 cause 44);
    // the adapter never forwards thinking configuration, so any object is accepted and dropped.
    thinking: z.record(z.string(), z.unknown()).optional(),
    context_management: z.object({ edits: z.array(z.object({ type: z.literal('clear_thinking_20251015'),
      keep: z.literal('all') }).strict()).max(1) }).strict().optional(),
    // Discarded, never forwarded: Claude Code 2.1.296 sends structured-output `format` next to `effort`
    // (#8223 cause 42), so any object is accepted here.
    output_config: z.record(z.string(), z.unknown()).optional(),
    // Unknown top-level keys are stripped, not refused: only the fields named above are forwarded, so a
    // new Claude Code request key must not break every turn again (#8223 cause 42). The forwarded parts
    // (messages, content blocks, tools, system) and the identity-bearing `metadata` stay strict.
  });
}

function respond(response: ServerResponse, status: number, message: string, type = 'invalid_request_error',
  headers: Record<string, string> = {}): void {
  response.writeHead(status, { 'content-type': 'application/json', ...headers });
  response.end(JSON.stringify({ type: 'error', error: { type, message } }));
}

type SdkFailure = { status: number; type: string; message: string; headers: Record<string, string> };

/**
 * The SDK-facing status for a failed gateway call (#8223 cause 48).
 *
 * Claude Code treats 401/403 from its API as "not signed in": on dev 2026-10-21 a transient local
 * failure answered as `403 Gateway unavailable` made the Claude agent adapter latch the backend as
 * signed out, and the owner saw "Your session has expired" on a fresh chat. So the adapter never
 * answers 401/403 for anything but a wrong loopback secret: an unavailable gateway or an unexpected
 * local error is a 503 the SDK retries with backoff; a rate limit is a 429; a refusal the gateway
 * made about this run (denied, fenced, invalid) is a 400 that ends the turn with a readable reason.
 */
function sdkFailure(error: unknown, phase: 'request' | 'invoke'): SdkFailure {
  if (error instanceof ChatDataError) {
    if (error.code === 'unavailable') return { status: 503, type: 'api_error', message: 'Gateway unavailable', headers: { 'retry-after': '2' } };
    if (error.code === 'rate_limited') return { status: 429, type: 'rate_limited_error', message: 'Gateway rate_limited',
      headers: { 'retry-after': String(Math.max(1, Math.ceil((error.retryAfterMs ?? 2000) / 1000))) } };
    return { status: 400, type: 'invalid_request_error', message: `Gateway ${error.code}`, headers: {} };
  }
  if (phase === 'invoke') return { status: 503, type: 'api_error', message: 'Gateway unavailable', headers: { 'retry-after': '2' } };
  return { status: 400, type: 'invalid_request_error', message: error instanceof Error ? error.message : 'Messages request failed', headers: {} };
}

/** One structured stderr line per failed gateway call (the adp-crew journal); never a body or a secret. */
function logFailure(route: 'messages' | 'tools', error: unknown, failure: SdkFailure, startedAt: number, report = defaultReport): void {
  report(JSON.stringify({
    event: 'crew_model_adapter_failure', route, status: failure.status,
    error_class: error instanceof Error ? error.name : typeof error,
    gateway_code: error instanceof ChatDataError ? error.code : undefined,
    gateway_status: error instanceof ChatDataError ? error.status : undefined,
    message: error instanceof ChatDataError ? undefined : error instanceof Error ? error.message.slice(0, 200) : undefined,
    // The route's own reason behind a local `unavailable` (#8223 cause 55: the journal said only
    // "unavailable" while every call failed on an expired token read). Static route text, never a body.
    cause: error instanceof ChatDataError && error.cause instanceof Error ? error.cause.message.slice(0, 200) : undefined,
    elapsed_ms: Date.now() - startedAt,
  }));
}

const defaultReport = (line: string) => { process.stderr.write(`${line}\n`); };

async function readBody(request: IncomingMessage, maxBytes: number): Promise<unknown> {
  // Bounded single buffer: the body is parsed once, never copied; the bound is the caller's limit
  // profile (64 KiB for the chat sandbox, 8 MiB for a Dev Box host driving Claude Code — #8223 cause 36).
  let size = 0;
  const chunks: Buffer[] = [];
  for await (const chunk of request) {
    size += chunk.length;
    if (size > maxBytes) throw new Error(`Messages request exceeds ${maxBytes} bytes`);
    chunks.push(chunk);
  }
  return JSON.parse(Buffer.concat(chunks).toString('utf8'));
}

/**
 * Relay the gateway's streamed Anthropic events to the SDK as they arrive (Dev Box host path).
 *
 * The first event is awaited before headers are written so a gateway refusal still answers with the
 * SDK error shape; after that, every event is forwarded verbatim except `message_start`, whose
 * `model` is rewritten to the approved id the SDK asked for, and `ping`, which the SDK does not
 * need. The SDK going away cancels the upstream body; a run or turn change mid-stream destroys the
 * response rather than letting a fenced run finish speaking.
 */
async function relayStream(client: ChatDataClient, modelId: string, modelRequest: ChatModelRequest, request: IncomingMessage,
  response: ServerResponse, signal: AbortSignal | undefined, fenced: () => boolean): Promise<void> {
  const upstream = new AbortController();
  const bounded = signal ? AbortSignal.any([signal, upstream.signal]) : upstream.signal;
  const iterator = client.invokeModelStream!(`sdk_${randomBytes(12).toString('hex')}`, modelRequest, bounded)[Symbol.asyncIterator]();
  const first = await iterator.next();
  signal?.throwIfAborted();
  if (fenced()) {
    await iterator.return?.();
    throw new ChatDataError('scope_mismatch');
  }
  let finished = false;
  // `response` closes when the SDK's socket goes away mid-reply (an aborted fetch), which is the
  // signal to stop paying for upstream tokens; it also closes after a normal end, hence `finished`.
  const onClose = () => { if (!finished) { upstream.abort(); void iterator.return?.(); } };
  response.on('close', onClose);
  response.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' });
  try {
    let next = first;
    while (!next.done) {
      const { event, data } = next.value;
      if (fenced()) throw new ChatDataError('scope_mismatch');
      if (event !== 'ping') {
        let payload = data;
        if (event === 'message_start') {
          try {
            const parsed = JSON.parse(data) as { message?: { model?: string } };
            if (parsed.message && typeof parsed.message === 'object') parsed.message.model = modelId;
            payload = JSON.stringify(parsed);
          } catch { /* forwarded as received */ }
        }
        response.write(`event: ${event}\ndata: ${payload}\n\n`);
      }
      next = await iterator.next();
    }
    finished = true;
    response.end();
  } finally {
    response.off('close', onClose);
    if (!finished) upstream.abort();
  }
}

export async function startCrewModelAdapter(client: ChatDataClient, modelId: string, signal?: AbortSignal, deliverResponse = true,
  limits: ModelRequestLimits = DEFAULT_MODEL_REQUEST_LIMITS, report: (line: string) => void = defaultReport) {
  const sdkRequestSchema = buildSdkRequestSchema(limits);
  const outgoingSchema = limits === DEFAULT_MODEL_REQUEST_LIMITS ? modelRequestSchema : buildModelRequestSchema(limits);
  const secret = randomBytes(32).toString('hex');
  const wireModelId = modelId;
  let gatewayError: ChatDataError | undefined;
  let scope = { client, modelId, signal, deliverResponse };
  let scopeCancellation = new AbortController();
  const bindTurn = (client: ChatDataClient, modelId: string, signal: AbortSignal, deliverResponse = true) => {
    scopeCancellation.abort();
    scopeCancellation = new AbortController();
    const bounded = AbortSignal.any([signal, scopeCancellation.signal]);
    scope = { client: client.withSignal(bounded), modelId, signal: bounded, deliverResponse };
    gatewayError = undefined;
  };
  const server = createServer(async (request, response) => {
    if (request.headers['x-api-key'] !== secret && request.headers.authorization !== `Bearer ${secret}`) {
      respond(response, 401, 'Unauthorized');
      return;
    }
    if (request.method === 'HEAD' && request.url === '/api/hello') {
      response.writeHead(204);
      response.end();
      return;
    }
    if ((request.method === 'GET' || request.method === 'POST') && /^\/tools(?:[/?]|$)/.test(request.url ?? '')) {
      const current = scope;
      const startedAt = Date.now();
      let phase: 'request' | 'invoke' = 'request';
      try {
        current.signal?.throwIfAborted();
        const body = request.method === 'POST' ? await readBody(request, limits.bodyBytes) : undefined;
        if (current !== scope || scopeCancellation.signal.aborted) throw new ChatDataError('scope_mismatch');
        phase = 'invoke';
        const result = await current.client.requestTools(request.method, request.url!, body);
        current.signal?.throwIfAborted();
        if (current !== scope || scopeCancellation.signal.aborted) throw new ChatDataError('scope_mismatch');
        response.writeHead(result.status, { 'content-type': 'application/json', 'cache-control': 'no-store' });
        response.end(JSON.stringify(result.body));
      } catch (error) {
        const failure = sdkFailure(error, phase);
        logFailure('tools', error, failure, startedAt, report);
        respond(response, failure.status, failure.message === 'Gateway unavailable' ? 'Crew tools unavailable' : failure.message,
          failure.type, failure.headers);
      }
      return;
    }
    if (request.method !== 'POST' || !['/v1/messages', '/v1/messages?beta=true'].includes(request.url ?? '') ||
      !request.headers['content-type']?.startsWith('application/json')) {
      respond(response, 400, 'Only JSON POST /v1/messages is supported');
      return;
    }
    const current = scope;
    const { client, modelId, signal, deliverResponse } = current;
    const startedAt = Date.now();
    let phase: 'request' | 'invoke' = 'request';
    try {
      signal?.throwIfAborted();
      const parsed = sdkRequestSchema.safeParse(await readBody(request, limits.bodyBytes));
      signal?.throwIfAborted();
      if (current !== scope || scopeCancellation.signal.aborted) throw new ChatDataError('scope_mismatch');
      if (!parsed.success) throw new Error(`Unsupported Messages payload: ${parsed.error.issues.map(issue => `${issue.path.join('.')}:${issue.code}`).join(', ')}`);
      if (parsed.data.model !== modelId && parsed.data.model !== wireModelId) throw new Error('Unsupported Messages model');
      const { model: _model, stream, temperature: _temperature, system, messages,
        metadata: _metadata, thinking: _thinking, context_management: _management, output_config: _output, ...data } = parsed.data;
      const reminders = messages.filter(message => message.role === 'system');
      // A host forwards the system prompt and Claude Code's `system`-role reminders exactly as sent: the
      // trailing reminder carries the cache breakpoint that caches the whole history, and the gateway
      // keeps it in conversation order (#8223 cause 51). The sandbox flattens system text and reminders
      // into the one string its contract allows (and has no cache markers to lose).
      const systemBlocks: SystemBlock[] = [
        ...(system === undefined ? [] : typeof system === 'string' ? [{ type: 'text' as const, text: system }] : system),
        ...(limits.cacheMarkers ? [] : reminders.flatMap(message => typeof message.content === 'string'
          ? [{ type: 'text' as const, text: message.content }] : message.content)),
      ];
      const systemForGateway: ChatModelRequest['system'] | undefined = limits.cacheMarkers ? system
        : !systemBlocks.length ? undefined : systemBlocks.map(block => block.text).filter(Boolean).join('\n');
      const conversation = limits.cacheMarkers ? messages : messages.filter(message => message.role !== 'system');
      const modelRequest: ChatModelRequest = {
        ...data, messages: conversation.map(message => message.role === 'system' ? message : ({
          role: message.role, content: typeof message.content === 'string' ? message.content : message.content.map(block =>
            block.type === 'tool_result' && Array.isArray(block.content)
              ? { ...block, content: block.content.map(item => item.text).join('\n') } : block),
        })) as ChatModelRequest['messages'],
        max_tokens: Math.min(data.max_tokens, limits.maxTokens),
        ...(systemForGateway === undefined ? {} : { system: systemForGateway }),
      };
      if (!outgoingSchema.safeParse(modelRequest).success) throw new Error('Unsupported Messages content');
      gatewayError = undefined;
      phase = 'invoke';
      if (stream && typeof client.invokeModelStream === 'function') {
        await relayStream(client, modelId, modelRequest, request, response, signal, () => current !== scope || scopeCancellation.signal.aborted);
        return;
      }
      const result = await client.invokeModel(`sdk_${randomBytes(12).toString('hex')}`, modelRequest, undefined, deliverResponse);
      if (result.modelId !== modelId) throw new ChatDataError('scope_mismatch');
      signal?.throwIfAborted();
      if (current !== scope || scopeCancellation.signal.aborted) throw new ChatDataError('scope_mismatch');
      const message = { id: `msg_${randomBytes(12).toString('hex')}`, type: 'message', role: 'assistant',
        model: result.modelId, content: result.content, stop_reason: result.stopReason, stop_sequence: null,
        usage: { input_tokens: result.usage.input_tokens, output_tokens: result.usage.output_tokens } };
      if (!stream) {
        response.writeHead(200, { 'content-type': 'application/json' });
        response.end(JSON.stringify(message));
        return;
      }
      response.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' });
      const event = (name: string, data: unknown) => response.write(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`);
      event('message_start', { type: 'message_start', message: { ...message, content: [], stop_reason: null,
        usage: { input_tokens: message.usage.input_tokens, output_tokens: 0 } } });
      for (const [index, block] of result.content.entries()) {
        const initial = block.type === 'text' ? { type: 'text', text: '' } :
          block.type === 'tool_use' ? { type: 'tool_use', id: block.id, name: block.name, input: {} } :
            { type: 'thinking', thinking: '', signature: '' };
        event('content_block_start', { type: 'content_block_start', index, content_block: initial });
        if (block.type === 'text') event('content_block_delta', { type: 'content_block_delta', index,
          delta: { type: 'text_delta', text: block.text } });
        if (block.type === 'tool_use') event('content_block_delta', { type: 'content_block_delta', index,
          delta: { type: 'input_json_delta', partial_json: JSON.stringify(block.input) } });
        if (block.type === 'thinking') {
          event('content_block_delta', { type: 'content_block_delta', index, delta: { type: 'thinking_delta', thinking: block.thinking } });
          event('content_block_delta', { type: 'content_block_delta', index, delta: { type: 'signature_delta', signature: block.signature } });
        }
        event('content_block_stop', { type: 'content_block_stop', index });
      }
      event('message_delta', { type: 'message_delta', delta: { stop_reason: result.stopReason, stop_sequence: null },
        usage: { output_tokens: message.usage.output_tokens } });
      event('message_stop', { type: 'message_stop' });
      response.end();
    } catch (error) {
      if (current === scope && error instanceof ChatDataError) gatewayError = error;
      const failure = sdkFailure(error, phase);
      // Request-shape refusals are logged too: a silent 400 here made Claude Code retry each turn with a
      // different, larger body and nobody could see why (#8223 cause 50).
      logFailure('messages', error, failure, startedAt, report);
      if (response.headersSent) response.destroy(error as Error);
      else respond(response, failure.status, failure.message, failure.type, failure.headers);
    }
  });
  // No connection cap: Claude Code's keep-alive chat socket, Kiro Crew's own title/model calls and the
  // adp-mcp.py tools shim legitimately run concurrently; a cap of 2 reset the third connection, which
  // Claude Code reported as "Network error. Please check your internet connection." (#8223 cause 41).
  // Every request is authenticated with the per-boot secret and the server binds to 127.0.0.1 only.
  server.requestTimeout = 10_000;
  server.headersTimeout = 10_000;
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  return { baseUrl: `http://127.0.0.1:${(server.address() as AddressInfo).port}`, secret,
    get gatewayError() { return gatewayError; },
    bindTurn,
    suspend: () => { scopeCancellation.abort(); },
    close: () => {
      scopeCancellation.abort();
      return new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
    } };
}
