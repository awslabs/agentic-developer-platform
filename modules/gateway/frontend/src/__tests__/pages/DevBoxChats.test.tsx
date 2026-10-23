import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import DevBoxChats from '@/pages/settings/DevBoxChats';
import { apiClient } from '@/services/api';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn() } }));

const rows = [
  { source: 'claude_code', conversation_id: 'claude-1', title: 'Review plan', started_at: '2026-01-01T10:00:00Z',
    last_activity_at: '2026-01-01T11:00:00Z', turn_count: 2, checkpoint_id: 'first', unreadable: false },
  { source: 'codex', conversation_id: 'codex-1', title: 'Debug backup', started_at: '2026-01-01T08:00:00Z',
    last_activity_at: '2026-01-01T08:00:00Z', turn_count: 1, checkpoint_id: 'first', unreadable: false },
  { source: 'kiro_crew', conversation_id: 'kiro-1', title: 'Unreadable', started_at: null,
    last_activity_at: null, turn_count: 0, checkpoint_id: 'first', unreadable: true },
];

beforeEach(() => {
  vi.mocked(apiClient.get).mockReset().mockImplementation(async endpoint => {
    if (endpoint.startsWith('/v1/crew/conversations?')) return { conversations: rows };
    if (endpoint.includes('claude_code/claude-1')) return { turns: [
      { role: 'user', time: '2026-01-01T10:00:00Z', text: 'Read the backup', collapsed: false },
      { role: 'assistant', time: '2026-01-01T11:00:00Z', text: 'Here it is', collapsed: true },
    ], has_more: false, unreadable: false, partial: false };
    if (endpoint.includes('codex/codex-1')) return { turns: [
      { role: 'user', time: '2026-01-01T08:00:00Z', text: 'Debug backup', collapsed: false },
    ], has_more: false, unreadable: false, partial: true };
    throw Error(`Unexpected endpoint: ${endpoint}`);
  });
});

describe('Dev Box backup conversations', () => {
  it('renders source list and archived turns with non-chat content collapsed', async () => {
    render(<DevBoxChats />);
    const list = await screen.findByRole('list', { name: 'Backup conversations' });
    expect(within(list).getAllByRole('listitem')).toHaveLength(3);
    expect(list).toHaveTextContent('Kiro Crew');
    expect(list).toHaveTextContent('Unreadable conversation');
    fireEvent.click(within(list).getByRole('button', { name: 'Review plan' }));
    const detail = await screen.findByRole('region', { name: 'Conversation detail' });
    expect(await within(detail).findByText('Here it is')).toBeInTheDocument();
    expect(within(detail).getByText('Read the backup')).toBeInTheDocument();
    expect(within(detail).getByText('Tool or reasoning content omitted')).toBeInTheDocument();
    expect(within(detail).getByText('Tool or reasoning content omitted').closest('details')).not.toHaveAttribute('open');
    expect(within(detail).queryByText(/PRIVATE REASONING/)).not.toBeInTheDocument();
    expect(within(detail).queryByRole('button', { name: /delete|edit|export/i })).not.toBeInTheDocument();
  });

  it('labels incomplete Codex history rather than pretending replies were archived', async () => {
    render(<DevBoxChats />);
    fireEvent.click(await screen.findByRole('button', { name: 'Debug backup' }));
    expect(await screen.findByText(/Codex backups contain user prompts only/)).toBeInTheDocument();
  });
});

describe('backup conversation controls', () => {
  it('loads another page of turns, filters by source, and clears an unrelated open detail', async () => {
    vi.mocked(apiClient.get).mockImplementation(async endpoint => {
      if (endpoint === '/v1/crew/conversations?limit=100') return { conversations: rows };
      if (endpoint === '/v1/crew/conversations?limit=100&source=codex') return { conversations: [rows[1]] };
      if (endpoint.includes('claude_code/claude-1?offset=0')) return { turns: [
        { role: 'user', time: '2026-01-01T10:00:00Z', text: 'First page', collapsed: false },
      ], has_more: true, unreadable: false, partial: false };
      if (endpoint.includes('claude_code/claude-1?offset=1')) return { turns: [
        { role: 'assistant', time: '2026-01-01T11:00:00Z', text: 'Second page', collapsed: true },
      ], has_more: false, unreadable: false, partial: false };
      throw Error(`Unexpected endpoint: ${endpoint}`);
    });
    render(<DevBoxChats />);
    fireEvent.click(await screen.findByRole('button', { name: 'Review plan' }));
    expect(await screen.findByText('First page')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Load more turns' }));
    expect(await screen.findByText('Second page')).toBeInTheDocument();
    expect(screen.getByRole('list', { name: 'Conversation turns' })).toHaveTextContent('First page');
    fireEvent.change(screen.getByRole('combobox', { name: 'Source' }), { target: { value: 'codex' } });
    expect(await screen.findByRole('button', { name: 'Debug backup' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Review plan' })).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Conversation detail' })).not.toBeInTheDocument();
  });

  it('opens an unreadable row without requesting or displaying archived content', async () => {
    render(<DevBoxChats />);
    fireEvent.click(await screen.findByRole('button', { name: 'Unreadable' }));
    expect(screen.getByRole('region', { name: 'Conversation detail' })).toHaveTextContent('Unreadable conversation');
    expect(vi.mocked(apiClient.get).mock.calls.every(([endpoint]) => !endpoint.includes('kiro_crew/kiro-1'))).toBe(true);
  });
});
