import { ChatDataClient, ChatDataError } from './gateway/chat-data-client';
import { startCrewModelAdapter } from './crew-model-adapter';

const model = 'gateway-selected-model';
const request = {
  model, max_tokens: 512, stream: true, system: [{ type: 'text', text: 'Assist the user' }],
  messages: [{ role: 'user', content: [{ type: 'text', text: 'create a file' }] }],
  tools: [{ name: 'Write', description: 'Write a file', input_schema: { type: 'object', properties: {} } }],
};

describe('loopback Messages adapter', () => {
  const invokeModel = jest.fn();
  let adapter: Awaited<ReturnType<typeof startCrewModelAdapter>>;
  beforeEach(async () => {
    invokeModel.mockReset().mockResolvedValue({ modelId: model, stopReason: 'tool_use',
      content: [{ type: 'text', text: 'I will write it.' },
        { type: 'tool_use', id: 'tool_1', name: 'Write', input: { file_path: '/tmp/workspace/a.txt', content: 'hello' } }],
      usage: { input_tokens: 12, output_tokens: 9 } });
    adapter = await startCrewModelAdapter({ invokeModel } as unknown as ChatDataClient, model);
  });
  afterEach(async () => adapter.close());

  async function post(body: unknown, secret = adapter.secret) {
    return fetch(`${adapter.baseUrl}/v1/messages`, { method: 'POST', headers: {
      'content-type': 'application/json', 'x-api-key': secret,
    }, body: JSON.stringify(body) });
  }

  it('streams SDK text and tool blocks from a gateway receipt in order', async () => {
    const response = await post(request);
    expect(response.status).toBe(200);
    const frames = (await response.text()).trim().split('\n\n').map(frame => JSON.parse(frame.split('\ndata: ')[1]));
    expect(frames.map(frame => frame.type)).toEqual([
      'message_start', 'content_block_start', 'content_block_delta', 'content_block_stop',
      'content_block_start', 'content_block_delta', 'content_block_stop', 'message_delta', 'message_stop',
    ]);
    expect(frames[5].delta).toEqual({ type: 'input_json_delta', partial_json: JSON.stringify({
      file_path: '/tmp/workspace/a.txt', content: 'hello',
    }) });
    expect(invokeModel).toHaveBeenCalledWith(expect.stringMatching(/^sdk_[a-f0-9]+$/), {
      max_tokens: 512, system: 'Assist the user', messages: request.messages, tools: request.tools,
    }, undefined, true);
  });

  it('rejects unauthorized, wrong-model, oversized, and unsupported requests before invocation', async () => {
    expect((await post(request, 'wrong')).status).toBe(401);
    expect((await post({ ...request, model: 'other' })).status).toBe(400);
    expect((await post({ ...request, metadata: { operator_id: 'forged' } })).status).toBe(400);
    expect((await post({ ...request, messages: [{ role: 'user', content: 'x'.repeat(70_000) }] })).status).toBe(400);
    expect(invokeModel).not.toHaveBeenCalled();
  });

  it('returns a non-streaming response with confirmed usage', async () => {
    const response = await post({ ...request, stream: false });
    expect(await response.json()).toMatchObject({ model, stop_reason: 'tool_use',
      usage: { input_tokens: 12, output_tokens: 9 } });
  });

  it('retains gateway rejection without suggesting a direct model retry', async () => {
    invokeModel.mockRejectedValueOnce(new ChatDataError('denied'));
    const response = await post(request);
    expect(response.status).toBe(403);
    expect(adapter.gatewayError).toMatchObject({ code: 'denied' });
  });

  it('normalizes validated cache hints on user, assistant, tool-use, tool-result, and tool-definition blocks', async () => {
    const cache = { cache_control: { type: 'ephemeral', ttl: '1h' } };
    const messages = [
      { role: 'user', content: [{ type: 'text', text: 'Create a file' }] },
      { role: 'assistant', content: [{ type: 'text', text: 'Writing it' },
        { type: 'tool_use', id: 'tool_1', name: 'Write', input: { content: 'hello', cache_control: 'tool input, not a hint' } }] },
      { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'tool_1', content: 'Wrote file' }] },
    ];
    const response = await post({ ...request, stream: false,
      messages: messages.map(message => ({ ...message, content: message.content.map(block => ({ ...block, ...cache })) })),
      tools: request.tools.map(tool => ({ ...tool, ...cache })), thinking: { type: 'disabled' },
    });
    expect(response.status).toBe(200);
    expect(invokeModel.mock.calls[0][1]).toEqual({
      messages, tools: request.tools, max_tokens: 512, system: 'Assist the user',
    });
  });

  it.each([
    { type: 'persistent' }, { type: 'ephemeral', ttl: 'forever' }, { type: 'ephemeral', identity: 'forged' },
  ])('rejects unsupported cache hints before gateway invocation: %j', async cache => {
    const response = await post({ ...request, messages: [{ role: 'user',
      content: [{ type: 'text', text: 'Hello', cache_control: cache }] }] });
    expect(response.status).toBe(400);
    expect(invokeModel).not.toHaveBeenCalled();
  });

  it.each([{ type: 'adaptive' }, { type: 'enabled', budget_tokens: 4096 }])(
    'rejects thinking settings the gateway cannot execute: %j', async thinking => {
      expect((await post({ ...request, thinking })).status).toBe(400);
      expect(invokeModel).not.toHaveBeenCalled();
    },
  );

  it.each([
    { role: 'user', content: [{ type: 'text', text: 'x'.repeat(32_001), cache_control: { type: 'ephemeral' } }] },
    { role: 'user', content: [{ type: 'tool_use', id: 'tool_1', name: 'Write', input: {}, cache_control: { type: 'ephemeral' } }] },
    { role: 'user', content: [{ type: 'text', text: 'Hello', identity: 'forged', cache_control: { type: 'ephemeral' } }] },
  ])('keeps gateway content limits and roles strict after cache normalization %#', async message => {
    expect((await post({ ...request, messages: [message] })).status).toBe(400);
    expect(invokeModel).not.toHaveBeenCalled();
  });

  it('normalizes SDK reminders and tool results without forwarding client identity or raising gateway limits', async () => {
    const response = await post({ ...request, stream: false, max_tokens: 32_000,
      system: [{ type: 'text', text: 'Assist the user', cache_control: { type: 'ephemeral' } }],
      messages: [request.messages[0], { role: 'system', content: [{ type: 'text', text: 'Tool reminder',
        cache_control: { type: 'ephemeral' } }] },
      { role: 'assistant', content: [{ type: 'tool_use', id: 'tool_1', name: 'Write', input: {} }] },
      { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'tool_1', content: [{ type: 'text', text: 'Wrote file' }] }] }],
      metadata: { user_id: 'untrusted-sdk-user' }, thinking: { type: 'disabled' },
      context_management: { edits: [{ type: 'clear_thinking_20251015', keep: 'all' }] },
      output_config: { effort: 'high' },
    });
    expect(response.status).toBe(200);
    expect(invokeModel).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({
      max_tokens: 10_000, system: 'Assist the user\nTool reminder',
      messages: [request.messages[0],
        { role: 'assistant', content: [{ type: 'tool_use', id: 'tool_1', name: 'Write', input: {} }] },
        { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'tool_1', content: 'Wrote file' }] }],
    }), undefined, true);
    expect(JSON.stringify(invokeModel.mock.calls[0][1])).not.toContain('untrusted-sdk-user');
  });
});
