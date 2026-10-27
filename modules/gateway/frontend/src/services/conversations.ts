/**
 * My conversations (#9026 / #9027): one entry per logical conversation across harnesses and origins.
 */
import { apiClient } from './api';

export type Harness = 'claude_code' | 'codex_cli' | 'kiro_crew' | 'web_chat' | 'cursor' | 'sdk' | 'kimi_code';
export type Origin = 'dev_box' | 'direct';

export interface ConversationSummary {
  harness: Harness | string | null;
  conversation_id: string;
  untracked: boolean;
  origin: Origin | string | null;
  title: string;
  started_at: string | null;
  last_activity_at: string | null;
  turns: number;
  models: string[];
  cost_usd: number;
}

export interface ConversationPage { conversations: ConversationSummary[]; next_before: string | null }

export interface ConversationTurn {
  role: string; time: string | null; text: string; collapsed: boolean; model?: string;
  input_tokens?: number | null; output_tokens?: number | null; cost_usd?: number;
}
export type ContentReason = 'ok' | 'not_logged' | 'not_retained' | 'unreadable';
export interface ConversationTurns {
  turns: ConversationTurn[]; content_available: boolean; content_reason?: ContentReason; request_count: number; latest_request_id: string | null;
}

export const CONTENT_REASON_TEXT: Record<ContentReason, string> = {
  ok: '',
  not_logged: 'The gateway kept no log for these requests. Showing one entry per request.',
  not_retained: 'The gateway kept a log but not its messages (requests this large are not retained by the scrubber). Showing one entry per request.',
  unreadable: 'The stored log could not be read right now. Showing one entry per request.',
};

export const HARNESS_LABEL: Record<string, string> = {
  claude_code: 'Claude Code', codex_cli: 'Codex', kiro_crew: 'Kiro Crew', web_chat: 'Web chat', cursor: 'Cursor', sdk: 'SDK', kimi_code: 'Kimi Code',
};
export const ORIGIN_LABEL: Record<string, string> = { dev_box: 'Dev Box', direct: 'Direct' };

export function harnessLabel(harness: string | null): string { return harness ? HARNESS_LABEL[harness] ?? harness : 'Unknown harness'; }
export function originLabel(origin: string | null): string { return origin ? ORIGIN_LABEL[origin] ?? origin : 'Unknown'; }

export function listConversations(params: { limit?: number; before?: string | null; harness?: string; origin?: string }, signal?: AbortSignal) {
  const query = new URLSearchParams();
  query.set('limit', String(params.limit ?? 50));
  if (params.before) query.set('before', params.before);
  if (params.harness) query.set('harness', params.harness);
  if (params.origin) query.set('origin', params.origin);
  return apiClient.get<ConversationPage>(`/v1/me/conversations?${query.toString()}`, signal);
}

export function getConversationTurns(harness: string, conversationId: string, signal?: AbortSignal) {
  return apiClient.get<ConversationTurns>(`/v1/me/conversations/${encodeURIComponent(harness)}/${encodeURIComponent(conversationId)}/turns`, signal);
}
