import { ChatDataError } from './gateway/chat-data-client';
import { executeSandboxTurn } from './sandbox-turn';
import { scopeReply } from './sandbox-model-refusal';

test.each(['chat_scope_redirect', 'chat_scope_clarify'])('scope %s records a normal reply without tools or failed status', async detail => {
  const error = new ChatDataError('denied', 403, undefined, undefined, undefined, detail);
  const client = { invokeModel: jest.fn().mockRejectedValue(error), submitTurnResult: jest.fn() };
  const data = { tools: () => [], record: jest.fn(), executeTool: jest.fn(), answerEvidence: () => undefined };
  const context = { messages: [], protectedMessageCount: 0, userMessage: 'Question', memories: [], attachments: [] };
  const history = await executeSandboxTurn({ client, data, context, turn: { ref: 'user_abc' } } as never);
  expect(data.record).toHaveBeenCalledWith(scopeReply(error));
  expect(data.executeTool).not.toHaveBeenCalled();
  expect(client.submitTurnResult).not.toHaveBeenCalled();
  expect(history.at(-1)).toEqual({ role: 'assistant', content: scopeReply(error) });
});

test('outages, budget refusal and arbitrary error text do not become scope replies', () => {
  for (const error of [new Error('chat_scope_redirect'),
    new ChatDataError('unavailable', 503, undefined, undefined, undefined, 'chat_scope_redirect'),
    new ChatDataError('denied', 403, undefined, undefined, undefined, 'budget_exceeded')]) {
    expect(scopeReply(error)).toBeUndefined();
  }
});
