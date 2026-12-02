import { apiClient } from './api';
import type { CredentialItem } from './credentials';

export type ProductAwsConnection = CredentialItem & { can_manage: boolean };
const root = (productId: string) => `/auth/credentials/aws/product/${encodeURIComponent(productId)}/connections`;
export const listProductAws = (productId: string) => apiClient.get<ProductAwsConnection[]>(root(productId));
export const productAwsSetup = (productId: string, id: string) => apiClient.get<{
  role_arn: string; region: string; launch_url: string; download_filename: string; download_base64: string;
}>(`/auth/credentials/aws/${encodeURIComponent(id)}/setup?product_id=${encodeURIComponent(productId)}`);
export const setProductAwsAgentAccess = (productId: string, id: string, enabled: boolean) =>
  apiClient.put(`${root(productId)}/${encodeURIComponent(id)}/agent-access`, { enabled });
export const disconnectProductAws = (productId: string, id: string) =>
  apiClient.post(`${root(productId)}/${encodeURIComponent(id)}/disconnect`, {});
export const shareProductAws = (productId: string, id: string) => apiClient.post<{
  credential_id: string; trust_policy: object;
}>(`${root(productId)}/${encodeURIComponent(id)}/share`, {});
export const productAwsTrust = (productId: string, id: string) => apiClient.get<{
  credential_id: string; trust_policy: object;
}>(`${root(productId)}/${encodeURIComponent(id)}/trust`);
