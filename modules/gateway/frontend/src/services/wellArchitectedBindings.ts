import { apiClient } from './api';
import { wellArchitectedPath, type SecurityBinding, type SecurityBindingOperation } from './l5Services';

export interface WellArchitectedCheckRequest {
  action: 'check' | 'update' | 'resume'; configuration_revision: number; binding_id: string;
}

export const readWellArchitectedBinding = (productId: string, projectId: string, bindingId: string) =>
  apiClient.requestWithEtag<SecurityBinding>(`${wellArchitectedPath(productId, projectId)}/bindings/${encodeURIComponent(bindingId)}`);

export const checkWellArchitectedBinding = (
  productId: string, projectId: string, body: WellArchitectedCheckRequest, etag: string, key: string,
) => apiClient.requestWithEtag<SecurityBindingOperation>(`${wellArchitectedPath(productId, projectId)}/binding-operations`, {
  method: 'POST', headers: { 'Idempotency-Key': key, 'If-Match': etag }, body,
});

export interface WellArchitectedProfileSelection {
  configuration_revision: number;
  native_resource_ref: import('./products').RecordReference;
  state: string;
  gaps: string[];
  provider_contacted: true;
}
export type WellArchitectedSetupRequest = {
  action: 'create' | 'link'; configuration_revision: number;
  native_resource_ref?: import('./products').RecordReference;
};
export const selectWellArchitectedProfile = (productId: string, projectId: string, revision: number, profileArn: string) =>
  apiClient.post<WellArchitectedProfileSelection>(`${wellArchitectedPath(productId, projectId)}/configuration/profile-selection`, {
    configuration_revision: revision, profile_arn: profileArn,
  });
export const setupWellArchitectedBinding = (productId: string, projectId: string, body: WellArchitectedSetupRequest, key: string) =>
  apiClient.requestWithEtag<SecurityBindingOperation>(`${wellArchitectedPath(productId, projectId)}/binding-operations`, {
    method: 'POST', headers: { 'Idempotency-Key': key }, body,
  });
