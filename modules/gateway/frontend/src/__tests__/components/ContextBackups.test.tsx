import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import ContextBackups from '@/components/devbox/ContextBackups';
import { apiClient } from '@/services/api';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn() } }));

const timestamp = new Date(Date.now() - 10 * 60_000).toISOString();
const checkpoint = (sequence: number, status = 'verified') => ({
  id: `private-${sequence}`, sequence, status, captured_at: timestamp, archive_size: 2_097_152,
  failure_class: status === 'failed' ? 'verification_failed' : null, is_latest_verified: sequence === 6,
});
let checkpoints: ReturnType<typeof checkpoint>[];
let selectedId: string | null;
let failList: boolean;
let failSelection: boolean;

beforeEach(() => {
  checkpoints = [];
  selectedId = null;
  failList = false;
  failSelection = false;
  vi.mocked(apiClient.get).mockReset().mockImplementation(async endpoint => {
    if (endpoint === '/v1/crew/checkpoints') {
      if (failList) throw { status: 503 };
      return { checkpoints };
    }
    if (endpoint === '/v1/crew/checkpoints/selection') {
      if (failSelection) throw { status: 503 };
      return { checkpoint_id: selectedId };
    }
    throw new Error(`Unexpected endpoint ${endpoint}`);
  });
});

describe('owner context backups', () => {
  it('shows exactly five newest verified rows with absolute and relative time and size, using selection not latest flag', async () => {
    checkpoints = [checkpoint(6), checkpoint(5), checkpoint(4), checkpoint(3), checkpoint(2), checkpoint(1), checkpoint(7, 'failed')];
    selectedId = 'private-4';
    render(<ContextBackups />);
    const panel = screen.getByRole('region', { name: 'Context backups' });
    await waitFor(() => expect(within(panel).getAllByRole('listitem')).toHaveLength(5));
    const rows = within(panel).getAllByRole('listitem');
    expect(rows[0]).toHaveTextContent('2.0 MB');
    expect(rows[0].querySelector('time')).toHaveAttribute('dateTime', timestamp);
    expect(rows[0]).toHaveTextContent('minutes ago');
    expect(rows[2]).toHaveTextContent('Restore point');
    expect(rows[0]).not.toHaveTextContent('Restore point');
    expect(panel).toHaveTextContent('The newest context backup failed at');
    expect(panel.textContent).not.toMatch(/private-[0-9]+/);
    expect(within(panel).queryByRole('button')).not.toBeInTheDocument();
    expect(within(panel).queryByRole('link')).not.toBeInTheDocument();
  });

  it('shows an empty warning and remains readable when no checkpoints exist', async () => {
    render(<ContextBackups />);
    expect(await screen.findByText(/No backups yet/)).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Context backups' })).toHaveTextContent('Captured every 15 minutes');
  });

  it('shows unavailable after list refusal rather than claiming backups are safe', async () => {
    failList = true;
    render(<ContextBackups />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Backup status unavailable');
    expect(screen.queryByText(/Restore point/)).not.toBeInTheDocument();
  });

  it('keeps older verified backups visible when the newest capture failed', async () => {
    checkpoints = [checkpoint(3, 'failed'), checkpoint(2), checkpoint(1)];
    render(<ContextBackups />);
    await screen.findByText(/The newest context backup failed at/);
    expect(screen.getAllByRole('listitem')).toHaveLength(2);
  });

  it('uses the latest-verified fallback only if selection cannot be read', async () => {
    checkpoints = [checkpoint(6), checkpoint(5)];
    failSelection = true;
    render(<ContextBackups />);
    await waitFor(() => expect(screen.getAllByRole('listitem')).toHaveLength(2));
    expect(screen.getAllByRole('listitem')[0]).toHaveTextContent('Restore point');
  });

  it('refreshes on focus without polling continuously', async () => {
    render(<ContextBackups />);
    await screen.findByText(/No backups yet/);
    checkpoints = [checkpoint(6)];
    selectedId = 'private-6';
    fireEvent.focus(window);
    await screen.findByText('Restore point');
    expect(vi.mocked(apiClient.get).mock.calls.filter(([endpoint]) => endpoint === '/v1/crew/checkpoints')).toHaveLength(2);
  });
});
