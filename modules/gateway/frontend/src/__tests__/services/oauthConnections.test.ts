import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiClient } from '@/services/api';
import { completeOAuthConnection, disconnectOAuthConnection, startOAuthConnection } from '@/services/oauthConnections';

vi.mock('@/services/api', () => ({ apiClient: { post: vi.fn(), delete: vi.fn() } }));

describe('OAuth connection routes', () => {
  beforeEach(() => vi.clearAllMocks());

  it('starts consent using the user OAuth route, not the GitHub App install route', async () => {
    vi.mocked(apiClient.post).mockResolvedValue({ authorization_url: 'https://example.com', state: 'state', session_uri: 'opaque' });
    await startOAuthConnection('atlassian');
    expect(apiClient.post).toHaveBeenCalledWith('/auth/connections/oauth/atlassian/start');
  });

  it('requests optional Slack write only after an explicit selection', async () => {
    vi.mocked(apiClient.post).mockResolvedValue({ authorization_url: 'https://example.com', state: 'state', session_uri: 'opaque' });
    await startOAuthConnection('slack');
    expect(apiClient.post).toHaveBeenCalledWith('/auth/connections/oauth/slack/start');
    await startOAuthConnection('slack', true);
    expect(apiClient.post).toHaveBeenLastCalledWith('/auth/connections/oauth/slack/start', { chat_write: true });
  });

  it('completes consent with the retained state and opaque session', async () => {
    await completeOAuthConnection('state', 'opaque');
    expect(apiClient.post).toHaveBeenCalledWith('/auth/connections/oauth/return', { state: 'state', session_uri: 'opaque' });
  });

  it('disconnects through the pointer-specific route', async () => {
    await disconnectOAuthConnection('slack');
    expect(apiClient.delete).toHaveBeenCalledWith('/auth/connections/oauth/slack');
  });
});
