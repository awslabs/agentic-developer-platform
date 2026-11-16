import { apiClient, buildQueryString } from './api';

export type ToolOutcome = 'authorized' | 'succeeded' | 'failed' | 'unknown' | 'denied';
export type ToolActivityScope = 'mine' | 'organization';
export type ToolOrigin = 'user_client' | 'dev_box' | 'adp_agent';
export interface ToolActivityItem {
  id: string;
  occurred_at: string;
  tool: string;
  outcome: ToolOutcome;
  origin?: ToolOrigin | null;
  user_id: string;
  run_id?: string | null;
  task_id?: string | null;
  receipt_id?: string | null;
  request_id?: string | null;
  execution_id?: string | null;
  denial_code?: string | null;
  estimated_cost_usd?: number | null;
  settled_cost_usd?: number | null;
  accounting_status?: string | null;
}
export interface ToolActivityPage {
  tenant_id: string;
  scope: ToolActivityScope;
  items: ToolActivityItem[];
  last_key: string | null;
}
export interface ToolActivityFilters {
  since: string;
  until: string;
  tool?: string;
  run_id?: string;
  outcome?: string;
}

export async function getToolActivity(scope: ToolActivityScope, filters: ToolActivityFilters, cursor?: string): Promise<ToolActivityPage> {
  return apiClient.get<ToolActivityPage>(`${scope === 'organization' ? '/admin' : '/me'}/tool-calls${buildQueryString({
    ...filters, page_size: 30, last_key: cursor,
  })}`);
}
