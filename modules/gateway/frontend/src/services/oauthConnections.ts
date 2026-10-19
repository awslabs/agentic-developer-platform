import { apiClient } from './api';

export interface OAuthProviderStatus {
  provider: string;
  service: string;
  status: 'setup_required' | 'deployment_incomplete' | 'registered' | 'unavailable';
  connection_status?: 'not_connected' | 'consent_paused' | 'reconnect_required' | 'verified' | 'unavailable';
  tool_setup_required?: boolean;
}

export interface OAuthAppStatus extends OAuthProviderStatus {
  developer_url: string;
  scopes: string[];
  callback_url?: string;
  manifest?: Record<string, unknown>;
  automation_state?: 'creating' | 'create_rejected' | 'credentials_saved' | 'ready' | 'unavailable';
  callback_configured?: boolean;
}

export function getOAuthProviders(): Promise<{ providers: OAuthProviderStatus[] }> {
  return apiClient.get('/auth/connections/oauth/providers');
}

export function getOAuthApp(provider: string): Promise<OAuthAppStatus> {
  return apiClient.get(`/admin/connections/oauth/${encodeURIComponent(provider)}/app`);
}

export function registerOAuthApp(provider: string, clientId: string, clientSecret: string): Promise<OAuthAppStatus> {
  return apiClient.post(`/admin/connections/oauth/${encodeURIComponent(provider)}/app`, { client_id: clientId, client_secret: clientSecret });
}

export function automateSlackApp(configurationToken: string): Promise<OAuthAppStatus> {
  return apiClient.post('/admin/connections/oauth/slack/app/automate', { configuration_token: configurationToken });
}

export interface OAuthStartResponse {
  authorization_url: string;
  state: string;
  session_uri: string;
}

export function startOAuthConnection(provider: string, chatWrite = false, reconnect = false): Promise<OAuthStartResponse> {
  const url = `/auth/connections/oauth/${encodeURIComponent(provider)}/start`;
  return chatWrite || reconnect
    ? apiClient.post<OAuthStartResponse>(url, { ...(chatWrite ? { chat_write: true } : {}), ...(reconnect ? { reconnect: true } : {}) })
    : apiClient.post<OAuthStartResponse>(url);
}

export function completeOAuthConnection(state: string, sessionUri: string): Promise<void> {
  return apiClient.post<void>('/auth/connections/oauth/return', { state, session_uri: sessionUri });
}

export function disconnectOAuthConnection(provider: string): Promise<void> {
  return apiClient.delete<void>(`/auth/connections/oauth/${encodeURIComponent(provider)}`);
}
