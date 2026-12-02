import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import SmartEndpoint from '@/pages/admin/SmartEndpoint';
import { getSmartEndpoint, requestToggle, type SmartEndpointState } from '@/services/smartEndpoint';

vi.mock('@/services/smartEndpoint', () => ({ getSmartEndpoint: vi.fn(), requestToggle: vi.fn() }));

const disabled: SmartEndpointState = { desired: 'disabled', observed: 'disabled', active_operation_id: null, events: [] };
const pending: SmartEndpointState = {
  desired: 'enabled', observed: 'disabled', active_operation_id: 'operation-1',
  events: [{ event_type: 'enable_admitted', created_at: '2026-01-02T03:04:05Z' }],
};

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(getSmartEndpoint).mockResolvedValue(disabled);
  vi.mocked(requestToggle).mockResolvedValue({ id: 'operation-1' });
});

describe('Smart Endpoint admin page', () => {
  it('shows observed state, recent events and the cost of enabling a GPU node', async () => {
    vi.mocked(getSmartEndpoint).mockResolvedValue(pending);
    render(<SmartEndpoint />);

    expect(await screen.findByText('Desired: enabled')).toBeInTheDocument();
    expect(screen.getByText('Observed: disabled')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('Provisioning…');
    expect(screen.getByRole('checkbox', { name: 'Enable Smart Endpoint' })).toBeDisabled();
    expect(screen.getByText(/one GPU node while enabled/)).toBeInTheDocument();
    expect(screen.getByText(/enable_admitted/)).toBeInTheDocument();
    expect(screen.getByText(/enable_admitted/).querySelector('time')).toHaveAttribute('dateTime', pending.events[0].created_at);
  });

  it('requests enabling and polls until the observed state matches the desired state', async () => {
    vi.mocked(getSmartEndpoint)
      .mockResolvedValueOnce(disabled)
      .mockResolvedValueOnce(pending)
      .mockResolvedValueOnce({ ...pending, observed: 'enabled', active_operation_id: null });
    render(<SmartEndpoint />);
    const checkbox = await screen.findByRole('checkbox', { name: 'Enable Smart Endpoint' });
    await waitFor(() => expect(checkbox).not.toBeDisabled());
    const interval = vi.spyOn(window, 'setInterval');
    await userEvent.click(checkbox);

    expect(requestToggle).toHaveBeenCalledWith('enable');
    expect(await screen.findByRole('status')).toHaveTextContent('Provisioning…');
    expect(checkbox).toBeChecked();
    expect(checkbox).toBeDisabled();

    expect(interval).toHaveBeenCalledWith(expect.any(Function), 10_000);
    await act(async () => { (interval.mock.calls.find(([, delay]) => delay === 10_000)?.[0] as () => void)(); });
    expect(screen.getByText('Observed: enabled')).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(checkbox).not.toBeDisabled();
    expect(getSmartEndpoint).toHaveBeenCalledTimes(3);
    interval.mockRestore();
  });

  it.each(['enable', 'disable'] as const)('keeps an admitted %s pending through refresh failures until polling recovers', async action => {
    const desired = action === 'enable' ? 'enabled' : 'disabled';
    const observed = action === 'enable' ? 'disabled' : 'enabled';
    const admitted: SmartEndpointState = { ...pending, desired, observed };
    const completed: SmartEndpointState = { ...admitted, observed: desired, active_operation_id: null };
    vi.mocked(getSmartEndpoint)
      .mockResolvedValueOnce({ ...disabled, desired: observed, observed })
      .mockRejectedValueOnce({ detail: 'Status refresh failed' })
      .mockRejectedValueOnce({ detail: 'Status is still unavailable' })
      .mockResolvedValueOnce(admitted)
      .mockResolvedValueOnce(completed);
    const { unmount } = render(<SmartEndpoint />);
    const checkbox = screen.getByRole('checkbox', { name: 'Enable Smart Endpoint' });
    await waitFor(() => expect(checkbox).not.toBeDisabled());
    vi.useFakeTimers();

    try {
      await act(async () => { fireEvent.click(checkbox); });

      expect(requestToggle).toHaveBeenCalledWith(action);
      expect(screen.getByRole('alert')).toHaveTextContent('Status refresh failed');
      expect(screen.getByRole('status')).toHaveTextContent('Provisioning…');
      expect(checkbox).toBeDisabled();
      expect(checkbox).toHaveProperty('checked', desired === 'enabled');
      expect(screen.getByText(`Desired: ${desired}`)).toBeInTheDocument();
      expect(screen.getByText(`Observed: ${observed}`)).toBeInTheDocument();
      expect(getSmartEndpoint).toHaveBeenCalledTimes(2);
      checkbox.click();
      expect(requestToggle).toHaveBeenCalledTimes(1);

      await act(async () => { await vi.advanceTimersByTimeAsync(9_999); });
      expect(getSmartEndpoint).toHaveBeenCalledTimes(2);
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      expect(getSmartEndpoint).toHaveBeenCalledTimes(3);
      expect(screen.getByRole('alert')).toHaveTextContent('Status is still unavailable');
      expect(screen.getByRole('status')).toHaveTextContent('Provisioning…');
      expect(checkbox).toBeDisabled();

      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(getSmartEndpoint).toHaveBeenCalledTimes(4);
      expect(screen.getByRole('status')).toHaveTextContent('Provisioning…');
      expect(checkbox).toBeDisabled();

      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(getSmartEndpoint).toHaveBeenCalledTimes(5);
      expect(screen.getByText(`Observed: ${desired}`)).toBeInTheDocument();
      expect(screen.queryByRole('status')).not.toBeInTheDocument();
      expect(checkbox).toHaveProperty('checked', desired === 'enabled');
      expect(checkbox).not.toBeDisabled();

      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(getSmartEndpoint).toHaveBeenCalledTimes(5);
    } finally {
      unmount();
      vi.useRealTimers();
    }
  });
});

it('shows a rejected enable request and leaves the confirmed checkbox state unchanged', async () => {
  vi.mocked(requestToggle).mockRejectedValue({ detail: 'Capacity request was refused' });
  render(<SmartEndpoint />);
  const checkbox = await screen.findByRole('checkbox', { name: 'Enable Smart Endpoint' });
  await waitFor(() => expect(checkbox).not.toBeDisabled());
  await userEvent.click(checkbox);

  expect(requestToggle).toHaveBeenCalledWith('enable');
  expect(await screen.findByRole('alert')).toHaveTextContent('Capacity request was refused');
  expect(checkbox).not.toBeChecked();
  expect(checkbox).not.toBeDisabled();
  expect(screen.getByText('Desired: disabled')).toBeInTheDocument();
  expect(getSmartEndpoint).toHaveBeenCalledTimes(1);
});

it('reverts a rejected disable request without hiding the observed enabled state', async () => {
  vi.mocked(getSmartEndpoint).mockResolvedValue({ ...disabled, desired: 'enabled', observed: 'enabled' });
  vi.mocked(requestToggle).mockRejectedValue({ message: 'Operation already active' });
  render(<SmartEndpoint />);
  const checkbox = await screen.findByRole('checkbox', { name: 'Enable Smart Endpoint' });
  await waitFor(() => expect(checkbox).toBeChecked());
  await userEvent.click(checkbox);

  expect(requestToggle).toHaveBeenCalledWith('disable');
  expect(await screen.findByRole('alert')).toHaveTextContent('Operation already active');
  expect(checkbox).toBeChecked();
  expect(screen.getByText('Observed: enabled')).toBeInTheDocument();
});
