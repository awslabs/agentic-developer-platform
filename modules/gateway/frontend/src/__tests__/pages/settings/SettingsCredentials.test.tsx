import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import SettingsCredentials from '@/pages/settings/SettingsCredentials';
import { listCredentials } from '@/services/credentials';
import { startOAuthConnection } from '@/services/oauthConnections';

vi.mock('@/services/credentials', () => ({
  listCredentials: vi.fn(), deleteCredential: vi.fn(),
  extractCredentialError: (error: Error) => error.message,
  getToolsConsent: vi.fn(), setCredentialAgentConsent: vi.fn(), setToolsConsent: vi.fn(),
}));
vi.mock('@/services/oauthConnections', () => ({ startOAuthConnection: vi.fn() }));
vi.mock('@/components/aws/BedrockAccountSelector', () => ({ BedrockAccountSelector: () => null }));

const mockOpen = vi.fn();
Object.defineProperty(window, 'open', { value: mockOpen, configurable: true });
const pat = {
  id: 'legacy-pat', service: 'github', label: 'github-pat', credential_type: 'bearer',
  scope: 'user', scopes: null, expires_at: null, last_used_at: null,
  strict: true, agent_consent: false, created_at: '2026-01-01', updated_at: null,
};
function renderPage(path = '/settings/credentials') {
  return render(<MemoryRouter initialEntries={[path]}><SettingsCredentials /></MemoryRouter>);
}

describe('GitHub PAT migration', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    vi.mocked(listCredentials).mockResolvedValue([pat]);
    vi.mocked(startOAuthConnection).mockResolvedValue({
      authorization_url: 'https://github.example.test/authorize', state: 'one-time-state', session_uri: 'one-time-session',
    });
  });

  it('starts one-click consent for a PAT without deleting it or putting its secret in the URL', async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole('button', { name: 'Migrate to GitHub connection' }));
    await waitFor(() => expect(mockOpen).toHaveBeenCalledWith('https://github.example.test/authorize', '_self'));
    expect(startOAuthConnection).toHaveBeenCalledWith('github');
    expect(JSON.parse(sessionStorage.getItem('oauth_connection_pending')!)).toEqual({
      state: 'one-time-state', session_uri: 'one-time-session', service: 'github',
    });
    expect(screen.getByRole('button', { name: 'Remove' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '+ Register GitHub PAT' })).not.toBeInTheDocument();
  });

  it('retains the PAT and reports a failed consent start without redirecting', async () => {
    vi.mocked(startOAuthConnection).mockRejectedValue(new Error('Provider unavailable'));
    renderPage();
    await userEvent.click(await screen.findByRole('button', { name: 'Migrate to GitHub connection' }));
    expect(await screen.findByText('Provider unavailable')).toBeInTheDocument();
    expect(mockOpen).not.toHaveBeenCalled();
    expect(sessionStorage.getItem('oauth_connection_pending')).toBeNull();
    expect(screen.getByRole('button', { name: 'Remove' })).toBeInTheDocument();
  });

  it('does not offer migration for an existing connection', async () => {
    vi.mocked(listCredentials).mockResolvedValue([{ ...pat, id: 'user-oauth', label: 'AgentCore OAuth', credential_type: 'oauth_token' }, pat]);
    renderPage();
    await screen.findByText('GitHub connection is active. Remove your old PAT when ready.');
    expect(startOAuthConnection).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Migrate to GitHub connection' })).not.toBeInTheDocument();
  });
});
