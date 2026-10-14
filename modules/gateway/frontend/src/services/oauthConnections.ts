import { apiClient } from './api';

export interface OAuthStartResponse {
  authorization_url: string;
  state: string;
  session_uri: string;
}

export function startOAuthConnection(provider: string): Promise<OAuthStartResponse> {
  return apiClient.post<OAuthStartResponse>(`/auth/connections/oauth/${encodeURIComponent(provider)}/start`);
}

export function completeOAuthConnection(state: string, sessionUri: string): Promise<void> {
  return apiClient.post<void>('/auth/connections/oauth/return', { state, session_uri: sessionUri });
}

export function disconnectOAuthConnection(provider: string): Promise<void> {
  return apiClient.delete<void>(`/auth/connections/oauth/${encodeURIComponent(provider)}`);
}
