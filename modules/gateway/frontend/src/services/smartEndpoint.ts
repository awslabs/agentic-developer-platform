import { apiClient } from './api';

export type SmartEndpointMode = 'enabled' | 'disabled';

export interface SmartEndpointState {
  desired: SmartEndpointMode;
  observed: SmartEndpointMode;
  active_operation_id: string | null;
  events: { event_type: string; created_at: string }[];
}

export type SmartEndpointAction = 'enable' | 'disable';

export function getSmartEndpoint(): Promise<SmartEndpointState> {
  return apiClient.get('/admin/smart-endpoint');
}

export function requestToggle(action: SmartEndpointAction): Promise<unknown> {
  return apiClient.request('/admin/smart-endpoint/operations', {
    method: 'POST',
    body: { action },
    headers: { 'Idempotency-Key': crypto.randomUUID() },
  });
}
