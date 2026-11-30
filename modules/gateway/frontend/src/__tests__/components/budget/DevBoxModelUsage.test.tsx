import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { DevBoxModelUsage } from '@/components/budget/DevBoxModelUsage';
import { getDevBoxUsage, type DevBoxUsage } from '@/services/budgetOverview';

vi.mock('@/services/budgetOverview', () => ({ getDevBoxUsage: vi.fn() }));
const data: DevBoxUsage = {
  month: '2026-11-01', observed_at: '2026-11-15T12:00:00Z', within_retention: true,
  models: [{ model: 'test-sonnet', requests: 4, input_tokens: 2000, output_tokens: 300,
    cache_read_input_tokens: 12000, cache_creation_input_tokens: 400,
    recorded_cost_usd: '1.250000', unpriced_requests: 0 }],
};

function show(month: string | undefined = data.month) {
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><DevBoxModelUsage month={month} /></QueryClientProvider>);
}

beforeEach(() => { vi.mocked(getDevBoxUsage).mockReset().mockResolvedValue(data); });

describe('Dev Box and Kiro Crew model breakdown', () => {
  it('loads only when expanded, bound to the selected month, with model and all token counters', async () => {
    show();
    expect(getDevBoxUsage).not.toHaveBeenCalled();
    await userEvent.click(screen.getByText('Dev Box & Kiro Crew model usage'));
    const table = await screen.findByRole('table', { name: 'Dev Box and Kiro Crew usage by model' });
    expect(getDevBoxUsage).toHaveBeenCalledWith('2026-11-01');
    for (const value of ['test-sonnet', '4', '2,000', '300', '12,000', '400', '$1.25']) expect(within(table).getByText(value)).toBeInTheDocument();
    expect(screen.getByText(/included in Cloud agents above/)).toBeInTheDocument();
    expect(screen.queryByRole('progressbar')).not.toBeInTheDocument();
  });

  it('keeps unavailable pricing and counters distinct from zero', async () => {
    vi.mocked(getDevBoxUsage).mockResolvedValue({ ...data, models: [
      { ...data.models[0], cache_read_input_tokens: null, unpriced_requests: 1 },
      { ...data.models[0], model: 'unpriced-model', recorded_cost_usd: null, unpriced_requests: 4 },
    ] });
    show();
    await userEvent.click(screen.getByText('Dev Box & Kiro Crew model usage'));
    expect(await screen.findByText('At least $1.25')).toBeInTheDocument();
    expect(screen.getByText('Not priced')).toBeInTheDocument();
    expect(screen.getByText('—')).toBeInTheDocument();
    expect(screen.queryByText('$0.00')).not.toBeInTheDocument();
  });

  it('shows a failed read without claiming no usage', async () => {
    vi.mocked(getDevBoxUsage).mockRejectedValue(new Error('unavailable'));
    show();
    await userEvent.click(screen.getByText('Dev Box & Kiro Crew model usage'));
    expect(await screen.findByText(/Dev Box model usage is unavailable/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry model usage' })).toBeInTheDocument();
    expect(screen.queryByText(/No Dev Box or Kiro Crew/)).not.toBeInTheDocument();
  });

  it('reports empty and expired records without inventing a cost', async () => {
    vi.mocked(getDevBoxUsage).mockResolvedValue({ ...data, models: [], within_retention: false });
    show();
    await userEvent.click(screen.getByText('Dev Box & Kiro Crew model usage'));
    expect(await screen.findByText(/No Dev Box or Kiro Crew model usage records/)).toBeInTheDocument();
    expect(screen.getByText(/older records in this month may have expired/)).toBeInTheDocument();
    expect(screen.queryByText('$0.00')).not.toBeInTheDocument();
  });
});
