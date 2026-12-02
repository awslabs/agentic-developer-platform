import { apiClient } from './api';
import { devOpsPath } from './l5Services';
import type { RecordReference } from './products';
export interface CodeReviewSelection {
  repository_ref: RecordReference; provider: 'gitlab'; registration_id: string; association_id: string; native_endpoint: string;
  automatic_review: false; verification_testing: boolean; review_depth: 'static-analysis' | 'verification-testing';
  change_number?: number;
}
export interface ReviewCredential { native_project_id: number; enabled: boolean; revision: number; status: string; repository?: string; error_code?: string | null }
export interface CodeReviewSetupRequest {
  configuration_revision: number; credential_revision: number; repository_ref: RecordReference; automatic_review: false;
  verification_testing: boolean; review_depth: CodeReviewSelection['review_depth']; acknowledge_credential_export: true;
}
export interface CodeReviewOperation {
  operation_id: string; state: string; revision: number; selection: CodeReviewSelection | null;
  gaps: ({ code: string; provider_code?: string } | string)[];
  native: { service_id?: string; association_id?: string; registration_submitted_at?: string; association_submitted_at?: string };
  request?: CodeReviewSetupRequest; idempotency_key?: string;
}
export interface InspectedChange {
  repository_ref: RecordReference; base_revision: string; head_revision: string; change_number: number;
  source_branch: string; target_branch: string; reference_url: string; review_depth: CodeReviewSelection['review_depth']; target_revision: string;
}
const credentialPath = (p: string) => `/v1/products/${encodeURIComponent(p)}/gitlab/devops-code-review`;
const path = (p: string, j: string, b: string) => `${devOpsPath(p, j)}/bindings/${encodeURIComponent(b)}/code-review/gitlab`;
export const readReviewCredentials = (p: string, signal?: AbortSignal) => apiClient.get<{ available: boolean; repositories: ReviewCredential[] }>(credentialPath(p), signal);
export const prepareReviewCredential = (p: string, repository: number, revision: number) =>
  apiClient.put<ReviewCredential>(credentialPath(p), { native_project_id: repository, expected_revision: revision, enabled: true });
export const readReviewOperations = (p: string, j: string, b: string, signal?: AbortSignal) => apiClient.get<{ items: CodeReviewOperation[] }>(path(p, j, b), signal);
export const connectReviewRepository = (p: string, j: string, b: string, request: CodeReviewSetupRequest, key: string, reconcile = false) =>
  apiClient.request<CodeReviewOperation>(path(p, j, b) + (reconcile ? '/reconcile' : ''), { method: 'POST', body: request, headers: { 'Idempotency-Key': key } });
export const inspectReviewChange = (p: string, j: string, b: string, revision: number, reference: RecordReference, number: number) =>
  apiClient.post<InspectedChange>(path(p, j, b) + '/inspect', { configuration_revision: revision, repository_ref: reference, change_number: number });
