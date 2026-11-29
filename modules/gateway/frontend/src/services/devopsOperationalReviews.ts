import { apiClient } from './api';
import { devOpsPath } from './l5Services';

export interface OperationalReviewDefinition {
  configuration_revision: number;
  name: string;
  policy_markdown: string;
  resource_arns: string[];
  tools: string[];
}
export interface OperationalReviewRun {
  run_id: string;
  review_id: string;
  state: string;
  scheduled_at: string;
  native_trigger_id: string | null;
  native_task_id: string | null;
  native_execution_id: string | null;
  cleanup_state: string;
  result_id: string | null;
  last_error: { code: string; message: string } | null;
  max_cost: string;
}
export interface OperationalReview {
  review_id: string;
  name: string;
  state: string;
  definition: OperationalReviewDefinition;
  native_asset_ref: { asset_id: string; version: number } | null;
  last_error: { code: string; message: string } | null;
  runs: OperationalReviewRun[];
}
const path = (product: string, project: string, binding: string) =>
  `${devOpsPath(product, project)}/bindings/${encodeURIComponent(binding)}/operational-reviews`;
export const listOperationalReviews = (product: string, project: string, binding: string) =>
  apiClient.get<{ reviews: OperationalReview[]; schedule_mode: 'bounded_once' }>(path(product, project, binding));
export const createOperationalReview = (product: string, project: string, binding: string,
  body: OperationalReviewDefinition, etag: string, receipt: string) =>
  apiClient.request<OperationalReview>(path(product, project, binding), {
    method: 'POST', body, headers: { 'If-Match': etag, 'Idempotency-Key': receipt },
  });
export const reconcileOperationalReview = (product: string, project: string, binding: string, review: string) =>
  apiClient.request<OperationalReview>(`${path(product, project, binding)}/${encodeURIComponent(review)}/reconcile`, { method: 'POST' });
export const scheduleOperationalReview = (product: string, project: string, binding: string, review: string,
  body: { configuration_revision: number; scheduled_at: string; max_cost: string; mode: 'once' }, etag: string, receipt: string) =>
  apiClient.request<OperationalReviewRun>(`${path(product, project, binding)}/${encodeURIComponent(review)}/runs`, {
    method: 'POST', body, headers: { 'If-Match': etag, 'Idempotency-Key': receipt },
  });
