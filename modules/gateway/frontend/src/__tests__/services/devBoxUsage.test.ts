import { beforeEach, expect, it, vi } from 'vitest';
import { apiClient } from '@/services/api';
import { getDevBoxUsage } from '@/services/budgetOverview';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn() } }));
beforeEach(() => vi.mocked(apiClient.get).mockReset());

it('binds the usage read to the month shown by the budget summary', async () => {
  const result = { month: '2026-11-01', models: [] };
  vi.mocked(apiClient.get).mockResolvedValue(result);
  expect(await getDevBoxUsage('2026-11-01')).toBe(result);
  expect(apiClient.get).toHaveBeenCalledWith('/me/budget/dev-box-usage?month=2026-11-01');
});

it('refuses a mismatched month instead of displaying another period as current', async () => {
  vi.mocked(apiClient.get).mockResolvedValue({ month: '2026-10-01', models: [] });
  await expect(getDevBoxUsage('2026-11-01')).rejects.toThrow('does not match the selected month');
});
