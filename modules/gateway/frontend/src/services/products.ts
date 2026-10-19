import { apiClient } from './api';

export interface ProductProfile {
  product_id: string;
  project_id: string;
  revision: number;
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

export const getProduct = (productId: string, projectId: string) =>
  apiClient.get<ProductProfile>(`/v1${productPath(productId, projectId)}`);

export const productReceipt = () => crypto.randomUUID().replace(/-/g, '');

export const createProduct = (name: string, purpose: string, intendedUsers: string[], receipt = productReceipt()) =>
  apiClient.request<ProductProfile>('/v1/products', {
    method: 'POST',
    headers: { 'Idempotency-Key': receipt },
    body: { name, purpose, intended_users: intendedUsers, starting_point: 'idea', project: { mode: 'create' } },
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
