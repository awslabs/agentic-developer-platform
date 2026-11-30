import { apiClient } from './api';

export interface SpendAmounts { direct_usd: string; cloud_usd: string; total_usd: string }
export interface MonthlySpend {
  month: string; resets_at: string; as_of: string; totals: SpendAmounts; daily_complete: boolean;
  days: (SpendAmounts & { date: string; in_progress: boolean })[];
}
export interface DevBoxModelUsage {
  model: string; requests: number; input_tokens: number; output_tokens: number;
  cache_read_input_tokens: number | null; cache_creation_input_tokens: number | null;
  recorded_cost_usd: string | null; unpriced_requests: number;
}
export interface DevBoxUsage {
  month: string; observed_at: string; within_retention: boolean; models: DevBoxModelUsage[];
}
export interface BudgetLimit { amount_usd: string | null; source: string | null; source_label: string | null; enforcement_mode: string | null }
export interface BudgetNode {
  key: string; kind: 'platform' | 'org' | 'team' | 'user'; name: string;
  org_id: string | null; team_id: string | null; person_anchor: string | null;
  configured_usd: string | null; effective: BudgetLimit; fallback: BudgetLimit; children: BudgetNode[];
}
export interface PeopleSpend {
  items: { person_anchor: string; name: string; email: string; spend: SpendAmounts; budget: BudgetLimit }[];
  total: number; page: number; page_size: number;
}
export const getMonthlySpend = () => apiClient.get<MonthlySpend>('/me/budget/monthly-spend');
export async function getDevBoxUsage(month: string): Promise<DevBoxUsage> {
  const result = await apiClient.get<DevBoxUsage>(`/me/budget/dev-box-usage?month=${encodeURIComponent(month)}`);
  if (result.month !== month) throw new Error('Dev Box usage does not match the selected month');
  return result;
}
export const getBudgetHierarchy = () => apiClient.get<BudgetNode>('/budget/hierarchy');
export const getPeopleSpend = (page: number, search: string) => apiClient.get<PeopleSpend>(`/budget/people-spend?page=${page}&search=${encodeURIComponent(search)}`);
