import { apiClient } from './api';

export interface BudgetBalance {
  limit_usd: string | null;
  spent_usd: string | null;
  reserved_usd: string | null;
  remaining_usd: string | null;
}

export interface FlowBudget {
  flow_id: string;
  observed_at: string;
  balance: BudgetBalance;
  run_limit_usd: string | null;
  concurrency: number | null;
  enforcement_enabled: boolean;
  accounting_incomplete: boolean;
}

export interface NodeBudget {
  flow_id: string;
  node_id: string;
  observed_at: string;
  enforcement_enabled: boolean;
  runs: { run_id: string; persona: string | null; last_call_at: string; balance: BudgetBalance }[];
  truncated: boolean;
}

export const getFlowBudget = (flowId: string, signal?: AbortSignal) =>
  apiClient.get<FlowBudget>(`/orchestration/flows/${encodeURIComponent(flowId)}/budget`, signal);

export const getNodeBudget = (flowId: string, nodeId: string, signal?: AbortSignal) =>
  apiClient.get<NodeBudget>(`/orchestration/flows/${encodeURIComponent(flowId)}/nodes/${encodeURIComponent(nodeId)}/budget`, signal);
