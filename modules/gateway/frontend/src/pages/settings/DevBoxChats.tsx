import { useEffect, useState } from 'react';
import { apiClient } from '@/services/api';

type Source = 'kiro_crew' | 'claude_code' | 'codex';
type Conversation = {
  source: Source;
  conversation_id: string;
  title: string;
  started_at: string | null;
  last_activity_at: string | null;
  turn_count: number;
  checkpoint_id: string;
  unreadable: boolean;
};
type Turn = { role: string; time: string; text: string; collapsed: boolean };
type Detail = { turns: Turn[]; has_more: boolean; unreadable: boolean; partial: boolean };

const sourceName: Record<Source, string> = { kiro_crew: 'Kiro Crew', claude_code: 'Claude Code', codex: 'Codex' };
const when = (value: string | null) => value ? new Date(value).toLocaleString() : 'Unknown';

export default function DevBoxChats() {
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [selected, setSelected] = useState<Conversation | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [offset, setOffset] = useState(0);
  const [detail, setDetail] = useState<Detail | null>(null);
  const [source, setSource] = useState<Source | ''>('');
  const [listError, setListError] = useState(false);
  const [detailError, setDetailError] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    apiClient.get<{ conversations: Conversation[] }>(`/v1/crew/conversations?limit=100${source ? `&source=${source}` : ''}`, controller.signal)
      .then(result => { setConversations(result.conversations); setListError(false); })
      .catch(() => { if (!controller.signal.aborted) setListError(true); });
    return () => controller.abort();
  }, [source]);

  useEffect(() => {
    if (!selected || selected.unreadable) return;
    const controller = new AbortController();
    const id = encodeURIComponent(selected.conversation_id);
    apiClient.get<Detail>(`/v1/crew/conversations/${selected.source}/${id}?offset=${offset}&limit=50`, controller.signal)
      .then(result => {
        setTurns(previous => offset ? [...previous, ...result.turns] : result.turns);
        setDetail(result);
        setDetailError(false);
      })
      .catch(() => { if (!controller.signal.aborted) setDetailError(true); });
    return () => controller.abort();
  }, [selected, offset]);

  const open = (chat: Conversation) => {
    setSelected(chat);
    setOffset(0);
    setTurns([]);
    setDetail(null);
    setDetailError(false);
  };

  return <main className="max-w-4xl p-6">
    <a href="/settings/dev-box" className="text-blue-600 underline">Back to Dev Box</a>
    <h1 className="mt-4 text-2xl font-semibold">My Dev Box chats</h1>
    <p className="mt-2 text-gray-600 dark:text-gray-300">Read-only conversations from verified context backups. Recent chats may not appear until the next backup.</p>
    <label className="mt-4 block">Source{' '}
      <select aria-label="Source" value={source} onChange={event => { setSelected(null); setConversations([]); setSource(event.target.value as Source | ''); }}>
        <option value="">All sources</option>
        {Object.entries(sourceName).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select>
    </label>
    {listError && <p role="alert">Could not load backup conversations. Please retry.</p>}
    {!listError && !conversations.length && <p>No conversations in verified backups yet.</p>}
    <ul aria-label="Backup conversations" className="mt-4 space-y-3">
      {conversations.map(chat => <li key={`${chat.checkpoint_id}:${chat.source}:${chat.conversation_id}`} className="rounded border p-3">
        <button type="button" className="text-left font-semibold text-blue-600 underline" onClick={() => open(chat)}>{chat.title}</button>
        <p>{sourceName[chat.source]} · Started {when(chat.started_at)} · Last activity {when(chat.last_activity_at)} · {chat.turn_count} turns</p>
        {chat.unreadable && <p role="status">Unreadable conversation in this backup</p>}
      </li>)}
    </ul>
    {selected && <section aria-label="Conversation detail" className="mt-8 border-t pt-4">
      <h2 className="text-xl font-semibold">{selected.title}</h2>
      <button type="button" onClick={() => setSelected(null)}>Close conversation</button>
      {selected.unreadable && <p role="status">Unreadable conversation in this backup.</p>}
      {detailError && <p role="alert">Could not read this conversation from its backup.</p>}
      {detail?.partial && <p role="status">Codex backups contain user prompts only. Assistant replies, reasoning and tool output are not archived.</p>}
      <ol aria-label="Conversation turns">
        {turns.map((turn, index) => <li key={`${index}:${turn.time}`} className="my-3 rounded border p-3">
          <strong>{turn.role}</strong> · <time dateTime={turn.time}>{when(turn.time)}</time>
          {turn.text && <p className="whitespace-pre-wrap break-words">{turn.text}</p>}
          {turn.collapsed && <details><summary>Tool or reasoning content omitted</summary><p>Not shown in this read-only view.</p></details>}
        </li>)}
      </ol>
      {detail?.has_more && <button type="button" onClick={() => setOffset(turns.length)}>Load more turns</button>}
    </section>}
  </main>;
}
