import { apiClient } from './api';

export interface RecordReference {
  tenant_id: string; project_id: string; source_connection_id: string;
  record_type: string; record_id: string; record_revision: string;
}

export interface FinancialAllocation {
  id: string; name: string; target_ref: RecordReference;
  amount: { amount: string; currency: string }; category: 'ai' | 'cloud' | 'other';
  period_start: string; period_end: string; approval_status: 'proposed';
  owner_ref: { kind: 'user'; id: string };
}

export interface ProductProfile {
  product_id: string;
  project_id: string;
  revision: number;
  project?: { id: string; name: string; owner_user_id: string };
  tenant_id: string;
  configuration: { financials?: { allocations?: FinancialAllocation[]; initiatives?: RecordReference[]; release_target_date?: string } };
  provenance?: { state: string; method: string; paths: string[]; source_refs: RecordReference[]; observed_at?: string; stale_after?: string }[];
  product: {
    name: string;
    purpose: string;
    intended_users: string[];
    owner_ref: { kind: string; id: string };
  };
}

export interface ProductSummary {
  id: string;
  name: string;
  revision: number;
  project_ids: string[];
}

export interface ProductPage {
  items: ProductSummary[];
  next_cursor: string | null;
}

export const productPath = (productId: string, projectId: string) =>
  `/products/${encodeURIComponent(productId)}/projects/${encodeURIComponent(projectId)}`;

export const listProducts = (cursor?: string) =>
  apiClient.get<ProductPage>(`/v1/products${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`);

export async function listProductScopes(productId: string): Promise<string[]> {
  let cursor: string | undefined;
  do {
    const page = await listProducts(cursor);
    const product = page.items.find((item) => item.id === productId);
    if (product) return product.project_ids;
    cursor = page.next_cursor ?? undefined;
  } while (cursor);
  return [];
}

export interface GovernedProject { id: string; name: string; product_id: string | null }
export interface ProjectPage { items: GovernedProject[]; next_cursor: string | null }

export type ProjectBindingVersion = { valid_to?: string } & (
  | { binding_id: string; project_id: string }
  | { relationship_id: string; to_ref: { record_type: 'project'; record_id: string; project_id: string } }
);
export interface ProjectBindingHistory { items: { relationship_versions: ProjectBindingVersion[] }[] }

export const listProjectBindings = (productId: string, projectId: string) =>
  apiClient.get<ProjectBindingHistory>(`/v1${productPath(productId, projectId)}/project-bindings`);

export const listProjects = (cursor?: string) =>
  apiClient.get<ProjectPage>(`/v1/projects${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`);

export const createScope = (productId: string, revision: number, name: string, receipt = productReceipt()) =>
  apiClient.request<ProductProfile>(`/v1/products/${encodeURIComponent(productId)}/projects`, {
    method: 'POST',
    headers: { 'Idempotency-Key': receipt, 'If-Profile-Revision': String(revision) },
    body: { mode: 'create', name },
  });

export const linkScope = (productId: string, revision: number, projectId: string, receipt = productReceipt()) =>
  apiClient.request<ProductProfile>(`/v1/products/${encodeURIComponent(productId)}/projects`, {
    method: 'POST',
    headers: { 'Idempotency-Key': receipt, 'If-Profile-Revision': String(revision) },
    body: { mode: 'select', project_id: projectId },
  });

export const unlinkScope = (productId: string, revision: number, projectId: string, receipt = productReceipt()) =>
  apiClient.request<ProductProfile>(`/v1${productPath(productId, projectId)}`, {
    method: 'DELETE',
    headers: { 'Idempotency-Key': receipt, 'If-Profile-Revision': String(revision) },
  });

export const getProduct = (productId: string, projectId: string) =>
  apiClient.get<ProductProfile>(`/v1${productPath(productId, projectId)}`);

export const productReceipt = () => crypto.randomUUID().replace(/-/g, '');

export const createProduct = (name: string, purpose: string, intendedUsers: string[], receipt = productReceipt()) =>
  apiClient.request<ProductProfile>('/v1/products', {
    method: 'POST',
    headers: { 'Idempotency-Key': receipt },
    body: { name, purpose, intended_users: intendedUsers, starting_point: 'idea', project: { mode: 'create' } },
  });

export const updateProject = (productId: string, projectId: string, revision: number, name: string, receipt = productReceipt()) =>
  apiClient.request<ProductProfile>(`/v1${productPath(productId, projectId)}/configuration`, {
    method: 'PATCH',
    headers: { 'Idempotency-Key': receipt, 'If-Profile-Revision': String(revision) },
    body: { name },
  });

export const updateProduct = (
  productId: string,
  projectId: string,
  revision: number,
  fields: { name: string; purpose: string; intended_users: string[] },
  receipt = productReceipt(),
) => apiClient.request<ProductProfile>(`/v1${productPath(productId, projectId)}`, {
  method: 'PATCH',
  headers: { 'Idempotency-Key': receipt, 'If-Profile-Revision': String(revision) },
  body: fields,
});

export interface OnboardingSession {
  id: string;
  product_id: string;
  project_id: string;
  revision: number;
  state: string;
  steps: Record<'information' | 'basic' | 'advanced' | 'financials', { status: string; reason?: string }>;
  progress: { completed: number; applicable: number; percentage: number; maturity: string };
}

export const startOnboarding = (productId: string, projectId: string, revision: number, receipt = productReceipt()) =>
  apiClient.request<OnboardingSession>(`/v1${productPath(productId, projectId)}/onboarding-sessions`, {
    method: 'POST',
    headers: { 'Idempotency-Key': receipt, 'If-Profile-Revision': String(revision) },
    body: {},
  });

export const getOnboarding = (productId: string, projectId: string, sessionId: string) =>
  apiClient.get<OnboardingSession>(`/v1${productPath(productId, projectId)}/onboarding-sessions/${encodeURIComponent(sessionId)}`);

export const listProductChanges = (productId: string, projectId: string) =>
  apiClient.get<{ items: { event_id: string; revision: number }[] }>(`/v1${productPath(productId, projectId)}/changes`);

export const saveFinancialsStep = (
  productId: string, projectId: string, sessionId: string, revision: number,
  financials: NonNullable<ProductProfile['configuration']['financials']>, receipt = productReceipt(),
) => apiClient.request<OnboardingSession>(`/v1${productPath(productId, projectId)}/onboarding-sessions/${encodeURIComponent(sessionId)}/steps/financials`, {
  method: 'PUT',
  headers: { 'Idempotency-Key': receipt, 'If-Profile-Revision': String(revision) },
  body: { action: 'save', configuration: { financials } },
});

export const setFinancialsApplicabilityStep = (
  productId: string, projectId: string, sessionId: string, revision: number,
  action: 'later' | 'not_applicable', reason: string, receipt = productReceipt(),
) => apiClient.request<OnboardingSession>(`/v1${productPath(productId, projectId)}/onboarding-sessions/${encodeURIComponent(sessionId)}/steps/financials`, {
  method: 'PUT',
  headers: { 'Idempotency-Key': receipt, 'If-Profile-Revision': String(revision) },
  body: { action, reason },
});
