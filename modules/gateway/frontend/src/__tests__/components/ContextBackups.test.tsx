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
  it('names disabled backups without scheduling unsupported API reads or claiming successful captures', () => {
    const health = { state: 'disabled', last_verified_at: timestamp, archive_size: 1024,
      last_attempt_at: timestamp, last_attempt_outcome: 'failed', consecutive_failures: 2,
      refusal_reason: 'CheckpointRefused: previous storage failure' };
    render(<ContextBackups health={health} />);
    expect(screen.getByTestId('checkpoint-health')).toHaveTextContent('Context backups are disabled');
    expect(screen.getByTestId('checkpoint-health')).toHaveTextContent('not being backed up');
    expect(screen.queryByText(/Captured every 15 minutes/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Backup status unavailable/)).not.toBeInTheDocument();
    fireEvent.focus(window);
    expect(apiClient.get).not.toHaveBeenCalled();
  });
  it('shows exactly five newest verified rows with absolute and relative time and size, using selection not latest flag', async () => {
    checkpoints = [checkpoint(6), checkpoint(5), checkpoint(4), checkpoint(3), checkpoint(2), checkpoint(1), checkpoint(7, 'failed')]
      .map(row => ({ ...row, archive_size: row.sequence * 1_048_576 })).reverse();
    selectedId = 'private-4';
    render(<ContextBackups />);
    const panel = screen.getByRole('region', { name: 'Context backups' });
    await waitFor(() => expect(within(panel).getAllByRole('listitem')).toHaveLength(5));
    const rows = within(panel).getAllByRole('listitem');
    expect(rows.map(row => within(row).getByText(/MB/).textContent)).toEqual(['6.0 MB', '5.0 MB', '4.0 MB', '3.0 MB', '2.0 MB']);
    expect(rows[0].querySelector('time')).toHaveAttribute('dateTime', timestamp);
    expect(rows[0]).toHaveTextContent(new Date(timestamp).toLocaleString());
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
    expect(screen.queryByRole('listitem')).not.toBeInTheDocument();
  });

  it('shows unavailable after list refusal rather than claiming backups are safe', async () => {
    failList = true;
    render(<ContextBackups />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Backup status unavailable');
    expect(screen.queryByText(/Restore point/)).not.toBeInTheDocument();
  });

  it('shows unavailable after a network failure', async () => {
    vi.mocked(apiClient.get).mockRejectedValue(new TypeError('Network request failed'));
    render(<ContextBackups />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Backup status unavailable');
  });

  it('keeps older verified backups visible when the newest capture failed', async () => {
    checkpoints = [checkpoint(3, 'failed'), checkpoint(2), checkpoint(1)];
    checkpoints[0] = { ...checkpoints[0], captured_at: '2026-10-23T12:34:00Z' };
    render(<ContextBackups />);
    const warning = await screen.findByText(/The newest context backup failed at/);
    expect(warning.querySelector('time')).toHaveAttribute('dateTime', checkpoints[0].captured_at);
    expect(warning).toHaveTextContent(new Date(checkpoints[0].captured_at).toLocaleString());
    expect(screen.getAllByRole('listitem')).toHaveLength(2);
  });

  it('excludes uploading and failed captures from the verified list', async () => {
    checkpoints = [checkpoint(4, 'uploading'), checkpoint(3, 'failed'), checkpoint(2), checkpoint(1)];
    render(<ContextBackups />);
    const panel = screen.getByRole('region', { name: 'Context backups' });
    await waitFor(() => expect(within(panel).getAllByRole('listitem')).toHaveLength(2));
    expect(within(panel).queryByRole('alert')).not.toBeInTheDocument();
  });

  it('uses the latest-verified fallback only if selection cannot be read', async () => {
    checkpoints = [checkpoint(6), checkpoint(5)];
    failSelection = true;
    render(<ContextBackups />);
    await waitFor(() => expect(screen.getAllByRole('listitem')).toHaveLength(2));
    expect(screen.getAllByRole('listitem')[0]).toHaveTextContent('Restore point');
  });

  it.each([null, 'private-unknown'])('does not badge a row when selection returns %s', async selection => {
    checkpoints = [checkpoint(6), checkpoint(5)];
    selectedId = selection;
    render(<ContextBackups />);
    await waitFor(() => expect(screen.getAllByRole('listitem')).toHaveLength(2));
    expect(screen.queryByText('Restore point')).not.toBeInTheDocument();
  });

  it.each([
    [Math.floor(512 * 1_048_576 * 0.8), false],
    [Math.ceil(512 * 1_048_576 * 0.8), true],
    [450 * 1_048_576, true],
  ] as const)('warns only when the newest verified archive exceeds the cap threshold (%s bytes)', async (size, expectedWarning) => {
    checkpoints = [{ ...checkpoint(5), archive_size: size }, { ...checkpoint(4), archive_size: 500 * 1_048_576 }];
    render(<ContextBackups />);
    const panel = screen.getByRole('region', { name: 'Context backups' });
    await waitFor(() => expect(within(panel).getAllByRole('listitem')).toHaveLength(2));
    const warning = within(panel).queryByRole('alert');
    if (expectedWarning) {
      expect(warning).toHaveTextContent(`${(size / 1_048_576).toFixed(1)} MB`);
      expect(warning).toHaveTextContent('512 MB');
      expect(warning).toHaveTextContent(/captures above the cap will be refused/i);
    } else {
      expect(warning).not.toBeInTheDocument();
    }
  });

  it('moves between empty, failed, unavailable and recovered states on focus', async () => {
    render(<ContextBackups />);
    await screen.findByText(/No backups yet/);
    checkpoints = [checkpoint(3, 'failed'), checkpoint(2)];
    selectedId = 'private-2';
    fireEvent.focus(window);
    await screen.findByText(/The newest context backup failed at/);
    expect(screen.getAllByRole('listitem')).toHaveLength(1);
    expect(screen.getByText('Restore point')).toBeInTheDocument();
    failList = true;
    fireEvent.focus(window);
    await screen.findByText(/Backup status unavailable/);
    expect(screen.queryByRole('listitem')).not.toBeInTheDocument();
    failList = false;
    checkpoints = [checkpoint(4), checkpoint(2)];
    selectedId = 'private-4';
    fireEvent.focus(window);
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
    expect(screen.getAllByRole('listitem')).toHaveLength(2);
    expect(screen.getAllByRole('listitem')[0]).toHaveTextContent('Restore point');
    expect(vi.mocked(apiClient.get).mock.calls.filter(([endpoint]) => endpoint === '/v1/crew/checkpoints')).toHaveLength(4);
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

  // The capture fails open, so nothing in the list below changes when a capture is refused: the
  // owner's box refused every capture from 2026-11-06 to 11-10 while its newest verified backup
  // sat in this list looking fine. The controller's verdict about the box is reported separately.
  it('reports a refused capture and the reason the box gave', async () => {
    checkpoints = [checkpoint(6)];
    render(<ContextBackups health={{
      state: 'failing', last_verified_at: '2026-11-06T09:55:00Z', archive_size: 534_000_000,
      last_attempt_at: '2026-11-10T19:13:00Z', last_attempt_outcome: 'failed', consecutive_failures: 33,
      refusal_reason: 'CheckpointRefused: Crew home exceeds the checkpoint size bound',
    }} />);
    const health = screen.getByTestId('checkpoint-health');
    expect(health).toHaveTextContent('33 backups of your Crew home failed');
    expect(health).toHaveTextContent('Crew home exceeds the checkpoint size bound');
    expect(health).toHaveTextContent(new Date('2026-11-06T09:55:00Z').toLocaleString());
    await waitFor(() => expect(screen.getAllByRole('listitem')).toHaveLength(1));
  });

  it('reports a running box whose captures silently stopped', async () => {
    render(<ContextBackups health={{
      state: 'stale', last_verified_at: '2026-11-06T09:55:00Z', archive_size: 1024, last_attempt_at: null,
      last_attempt_outcome: null, consecutive_failures: 0, refusal_reason: null,
    }} />);
    expect(screen.getByTestId('checkpoint-health')).toHaveTextContent('has not been backed up since');
    await screen.findByText(/No backups yet/);
  });

  it.each(['healthy', 'unknown'] as const)('says nothing extra when backups are %s', async state => {
    checkpoints = [checkpoint(6)];
    render(<ContextBackups health={{
      state, last_verified_at: timestamp, archive_size: 1024, last_attempt_at: timestamp,
      last_attempt_outcome: 'verified', consecutive_failures: 0, refusal_reason: null,
    }} />);
    await waitFor(() => expect(screen.getAllByRole('listitem')).toHaveLength(1));
    expect(screen.queryByTestId('checkpoint-health')).not.toBeInTheDocument();
  });
});
