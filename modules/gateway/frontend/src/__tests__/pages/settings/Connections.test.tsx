/**
 * Connections page component tests.
 *
 * Issue #477: Test coverage for the Connections page (parent #465).
 * Uses React Testing Library with mocked services.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { StrictMode } from 'react';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation } from 'react-router-dom';
import Connections from '@/pages/settings/Connections';
import { ToastProvider } from '@/contexts/ToastContext';

vi.mock('@/hooks/useFeatures', () => ({ useRevalidatingFeaturesQuery: () => ({ data: { assistant_ui: false } }) }));

// Mock the connections service
vi.mock('@/services/connections', () => ({
  startGitHubInstall: vi.fn(),
  listConnections: vi.fn(),
  deleteGitHubConnection: vi.fn(),
  getGitHubAppStatus: vi.fn(),
  startGitHubAppRegistration: vi.fn(),
  rotateGitHubAppKey: vi.fn(),
  disconnectGitHubApp: vi.fn(),
  registerManualGitHubApp: vi.fn(),
}));

vi.mock('@/services/workspaces', () => ({ switchWorkspace: vi.fn() }));
vi.mock('@/components/aws/BedrockAccountSelector', () => ({ BedrockAccountSelector: () => null }));
vi.mock('@/services/credentials', async (importOriginal) => ({ ...await importOriginal<typeof import('@/services/credentials')>(), listCredentials: vi.fn(), deleteCredential: vi.fn(), setCredentialAgentConsent: vi.fn() }));
vi.mock('@/services/oauthConnections', () => ({ startOAuthConnection: vi.fn(), completeOAuthConnection: vi.fn(), disconnectOAuthConnection: vi.fn(), getOAuthProviders: vi.fn(), getOAuthApp: vi.fn(), registerOAuthApp: vi.fn(), automateSlackApp: vi.fn() }));
import { switchWorkspace } from '@/services/workspaces';
import { deleteCredential, listCredentials, setCredentialAgentConsent } from '@/services/credentials';
import { startOAuthConnection, completeOAuthConnection, disconnectOAuthConnection, getOAuthProviders, getOAuthApp, registerOAuthApp, automateSlackApp } from '@/services/oauthConnections';

// Connections calls useAuth() to read the current user (free-tier banner gating)
// and hasRole for platform_admin check. Mock both.
// Default: non-admin. Tests that need admin override this via mockUseAuth.
const mockUseAuth = vi.fn(() => ({
  user: { orgId: 'org-test' },
  hasRole: () => false,
}));
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => mockUseAuth(),
}));

import {
  startGitHubInstall,
  listConnections,
  deleteGitHubConnection,
  getGitHubAppStatus,
  startGitHubAppRegistration,
  registerManualGitHubApp,
} from '@/services/connections';

const mockStartGitHubInstall = startGitHubInstall as ReturnType<typeof vi.fn>;
const mockListConnections = listConnections as ReturnType<typeof vi.fn>;
const mockDeleteGitHubConnection = deleteGitHubConnection as ReturnType<typeof vi.fn>;
const mockGetGitHubAppStatus = getGitHubAppStatus as ReturnType<typeof vi.fn>;
const mockRegisterManualGitHubApp = registerManualGitHubApp as ReturnType<typeof vi.fn>;

function renderConnections(initialEntries: string[] = ['/settings/connections']) {
  return render(
    <MemoryRouter initialEntries={initialEntries}>
      <ToastProvider>
        <Connections />
      </ToastProvider>
    </MemoryRouter>,
  );
}

function LocationProbe() {
  const { pathname } = useLocation();
  return <output data-testid="current-path">{pathname}</output>;
}

describe('Connections Page', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUseAuth.mockReturnValue({ user: { orgId: 'org-test' }, hasRole: () => false });
    vi.mocked(getOAuthProviders).mockResolvedValue({ providers: [
      { provider: 'github', service: 'github', status: 'registered' },
      { provider: 'atlassian', service: 'jira', status: 'registered' },
      { provider: 'slack', service: 'slack', status: 'registered' },
    ] });
    mockListConnections.mockResolvedValue({ connections: [] });
    vi.mocked(listCredentials).mockResolvedValue([]);
    window.sessionStorage.clear();
    vi.mocked(completeOAuthConnection).mockResolvedValue(undefined);
    vi.mocked(disconnectOAuthConnection).mockResolvedValue(undefined);
    // Default: app is registered so Install button is visible (existing test expectations)
    mockGetGitHubAppStatus.mockResolvedValue({
      registered: true,
      app_slug: 'adp-agent',
      app_id: '123',
      owner_type: 'Organization',
      created_at: '2026-06-01T00:00:00Z',
    });
  });

  describe('Empty state rendering', () => {
    it('renders page header and GitHub tile', async () => {
      renderConnections();

      expect(screen.getByText('Connections')).toBeInTheDocument();
      expect(screen.getByText('GitHub')).toBeInTheDocument();
      await waitFor(() => {
        expect(screen.getByText('Install on GitHub')).toBeInTheDocument();
      });
    });

    it('shows disconnected provider rows separately from the GitHub App tile', async () => {
      renderConnections();

      await waitFor(() => {
        expect(screen.getByRole('heading', { name: 'Slack' })).toBeInTheDocument();
        expect(screen.queryByText('Google')).not.toBeInTheDocument();
      });
      expect(screen.getAllByText('Not connected')).toHaveLength(3);
      expect(screen.queryByText('Coming soon')).not.toBeInTheDocument();
    });

    it('renders user-owned OAuth pointer scopes and last-used metadata without confusing PATs or App installs', async () => {
      vi.mocked(listCredentials).mockResolvedValue([
        {
          id: 'pointer', scope: 'user', service: 'jira', credential_type: 'oauth_token',
          label: 'AgentCore OAuth', provider: 'agentcore-identity', agent_consent: true, scopes: { oauth_scopes: ['read:jira-work'] },
          last_used_at: '2026-10-12T12:00:00Z',
        },
        { id: 'pat', scope: 'user', service: 'github', credential_type: 'bearer', label: 'PAT' },
        { id: 'fake', scope: 'user', service: 'github', credential_type: 'oauth_token', provider: 'custom', label: 'AgentCore OAuth' },
      ] as never);
      renderConnections();

      const accounts = await screen.findByRole('region', { name: 'Service connections' });
      expect(accounts).toHaveTextContent('Atlassian (Jira)Connected');
      expect(accounts).toHaveTextContent('read:jira-work');
      expect(screen.getByRole('checkbox', { name: 'Allow agents to use Atlassian (Jira)' })).toBeChecked();
      expect(accounts).toHaveTextContent(new Date('2026-10-12T12:00:00Z').toLocaleString());
      expect(accounts).toHaveTextContent('Your accountNot connected');
      expect(accounts).toHaveTextContent('SlackNot connected');
    });

    it('distinguishes a connected pointer with agent access disabled', async () => {
      vi.mocked(listCredentials).mockResolvedValue([{
        id: 'pointer', scope: 'user', service: 'slack', credential_type: 'oauth_token',
        provider: 'agentcore-identity', agent_consent: false, scopes: { oauth_scopes: ['users:read'] },
      }] as never);
      renderConnections();
      const accounts = await screen.findByRole('region', { name: 'Service connections' });
      expect(accounts).toHaveTextContent('SlackConnected');
      expect(screen.getByRole('checkbox', { name: 'Allow agents to use Slack' })).not.toBeChecked();
      expect(screen.queryByRole('button', { name: 'Re-consent Slack test-channel posting' })).not.toBeInTheDocument();
    });

    it('shows setup required instead of a broken connect action', async () => {
      vi.mocked(getOAuthProviders).mockResolvedValue({ providers: [
        { provider: 'atlassian', service: 'jira', status: 'setup_required' },
      ] });
      renderConnections();
      await screen.findByText('A platform administrator needs to set up Atlassian (Jira) before you can connect.');
      expect(screen.queryByRole('button', { name: 'Connect Atlassian (Jira)' })).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Set up Atlassian (Jira)' })).not.toBeInTheDocument();
      expect(startOAuthConnection).not.toHaveBeenCalled();
    });

    it('does not offer app creation when readiness is unknown', async () => {
      mockUseAuth.mockReturnValue({ user: { orgId: 'org-test' }, hasRole: () => true });
      vi.mocked(getOAuthProviders).mockRejectedValue(new Error('Unavailable'));
      renderConnections();
      await screen.findAllByText('Unavailable');
      expect(screen.queryByRole('button', { name: 'Set up Atlassian (Jira)' })).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Connect Atlassian (Jira)' })).not.toBeInTheDocument();
    });

    it('automates Slack setup without showing client credentials to the administrator', async () => {
      mockUseAuth.mockReturnValue({ user: { orgId: 'org-test' }, hasRole: () => true });
      const app = { provider: 'slack', service: 'slack', status: 'setup_required' as const,
        developer_url: 'https://api.slack.com/apps', scopes: ['users:read'] };
      vi.mocked(getOAuthProviders).mockResolvedValue({ providers: [app] });
      vi.mocked(getOAuthApp).mockResolvedValue(app);
      vi.mocked(automateSlackApp).mockResolvedValue({ ...app, status: 'registered', automation_state: 'ready',
        callback_configured: true, callback_url: 'https://bedrock-agentcore.us-east-1.amazonaws.com/identities/oauth2/callback/fixture' });
      renderConnections();
      await userEvent.click(await screen.findByRole('button', { name: 'Set up Slack' }));
      await userEvent.type(await screen.findByLabelText('App configuration access token'), 'private-configuration-token');
      await userEvent.click(screen.getByRole('button', { name: 'Create and register Slack app' }));
      expect(await screen.findByText('ADP saved this callback in Slack. You can now connect your account.')).toBeInTheDocument();
      expect(automateSlackApp).toHaveBeenCalledExactlyOnceWith('private-configuration-token');
      expect(registerOAuthApp).not.toHaveBeenCalled();
      expect(window.sessionStorage.getItem('private-configuration-token')).toBeNull();
      expect(screen.queryByLabelText('App configuration access token')).not.toBeInTheDocument();
    });

    it('requires explicit reconnect for an unqualified Jira account without deleting it', async () => {
      vi.mocked(getOAuthProviders).mockResolvedValue({ providers: [{ provider: 'atlassian', service: 'jira',
        status: 'registered', connection_status: 'reconnect_required', tool_setup_required: true }] });
      vi.mocked(listCredentials).mockResolvedValue([{ id: 'pointer', scope: 'user', service: 'jira', credential_type: 'oauth_token',
        provider: 'agentcore-identity', agent_consent: true, scopes: { oauth_scopes: ['read:jira-work'] } }] as never);
      vi.mocked(startOAuthConnection).mockRejectedValue(new Error('Consent preview stopped'));
      renderConnections();
      await userEvent.click(await screen.findByRole('button', { name: 'Reconnect Atlassian (Jira)' }));
      expect(startOAuthConnection).toHaveBeenCalledExactlyOnceWith('atlassian', false, true);
      expect(disconnectOAuthConnection).not.toHaveBeenCalled();
      expect(deleteCredential).not.toHaveBeenCalled();
    });

    it('shows remaining tool activation even after an account is verified', async () => {
      vi.mocked(getOAuthProviders).mockResolvedValue({ providers: [{ provider: 'atlassian', service: 'jira',
        status: 'registered', connection_status: 'verified', tool_setup_required: true }] });
      vi.mocked(listCredentials).mockResolvedValue([{ id: 'pointer', scope: 'user', service: 'jira', credential_type: 'oauth_token',
        provider: 'agentcore-identity', agent_consent: true, scopes: { oauth_scopes: ['read:jira-work', 'read:me'] } }] as never);
      renderConnections();
      expect(await screen.findByText('Account verified')).toBeInTheDocument();
      expect(screen.getByText(/administrator still needs to activate tools/)).toBeInTheDocument();
    });

    it('registers an app inside its existing card and shows the exact provider callback', async () => {
      mockUseAuth.mockReturnValue({ user: { orgId: 'org-test' }, hasRole: () => true });
      const app = { provider: 'atlassian', service: 'jira', status: 'setup_required' as const,
        developer_url: 'https://developer.atlassian.com/console/myapps/', scopes: ['read:jira-work'] };
      vi.mocked(getOAuthProviders).mockResolvedValue({ providers: [app] });
      vi.mocked(getOAuthApp).mockResolvedValue(app);
      const registered = { ...app, status: 'registered' as const,
        callback_url: 'https://bedrock-agentcore.us-east-1.amazonaws.com/identities/oauth2/callback/unique' };
      vi.mocked(registerOAuthApp).mockResolvedValue(registered);
      renderConnections();
      await userEvent.click(await screen.findByRole('button', { name: 'Set up Atlassian (Jira)' }));
      await userEvent.type(await screen.findByLabelText('Client ID'), 'client-id');
      await userEvent.type(screen.getByLabelText('Client secret'), 'private-secret');
      vi.mocked(getOAuthProviders).mockResolvedValue({ providers: [registered] });
      await userEvent.click(screen.getByRole('button', { name: 'Register Atlassian (Jira) app' }));
      expect(registerOAuthApp).toHaveBeenCalledExactlyOnceWith('atlassian', 'client-id', 'private-secret');
      expect(await screen.findByLabelText('Callback URL')).toHaveValue(registered.callback_url);
      expect(screen.queryByLabelText('Client secret')).not.toBeInTheDocument();
      expect(await screen.findByRole('button', { name: 'Connect Atlassian (Jira)' })).toBeInTheDocument();
    });

    it('does not present a failed pointer lookup as disconnected', async () => {
      vi.mocked(listCredentials).mockRejectedValue(new Error('Offline'));
      renderConnections();
      expect(await screen.findByRole('alert')).toHaveTextContent('Could not load third-party connections');
      expect(screen.queryByText('Not connected')).not.toBeInTheDocument();
    });

    it('shows no installation cards when connections list is empty', async () => {
      renderConnections();

      await waitFor(() => {
        expect(screen.getByText('Install on GitHub')).toBeInTheDocument();
      });
      expect(screen.queryByText('Disconnect')).not.toBeInTheDocument();
    });
  });

  describe('OAuth consent and account actions', () => {
    const pointer = {
      id: 'pointer', scope: 'user', service: 'jira', credential_type: 'oauth_token',
      label: 'AgentCore OAuth', provider: 'agentcore-identity', agent_consent: true, scopes: { oauth_scopes: ['read:jira-work'] }, last_used_at: null,
    };

    it.each(['returned', 'error'])('handles a PAT migration return through Connections (%s) without deleting the PAT', async (consent) => {
      const pat = { id: 'legacy-pat', service: 'github', scope: 'user', label: 'github-pat', credential_type: 'bearer', agent_consent: false };
      vi.mocked(listCredentials).mockResolvedValue([pat] as never);
      vi.mocked(startOAuthConnection).mockResolvedValue({
        authorization_url: 'https://github.example.test/authorize', state: 'migration-state', session_uri: 'migration-session',
      });
      window.sessionStorage.setItem('oauth_connection_pending', JSON.stringify({
        state: 'migration-state', session_uri: 'migration-session', service: 'github',
      }));

      if (consent === 'returned') {
        vi.mocked(listCredentials).mockResolvedValue([pat, { ...pointer, service: 'github' }] as never);
      }
      renderConnections([`/settings/connections?oauth_consent=${consent}`]);
      if (consent === 'returned') {
        expect(await screen.findByText('Third-party account connected.')).toBeInTheDocument();
        expect(completeOAuthConnection).toHaveBeenCalledExactlyOnceWith('migration-state', 'migration-session');
        await userEvent.click(screen.getByText('Personal account access (optional)'));
        expect(await screen.findByRole('button', { name: 'Disconnect GitHub' })).toBeInTheDocument();
      } else {
        expect(await screen.findByText(/Consent was cancelled or expired/)).toBeInTheDocument();
        expect(completeOAuthConnection).not.toHaveBeenCalled();
        expect(screen.queryByText('Third-party account connected.')).not.toBeInTheDocument();
      }
      expect(window.sessionStorage.getItem('oauth_connection_pending')).toBeNull();
      expect(deleteCredential).not.toHaveBeenCalled();
    });

    it('connects GitHub with repository access only when the owner ticks it (#8555)', async () => {
      const locationSpy = vi.spyOn(window, 'location', 'get');
      const location = { ...window.location, href: '' };
      locationSpy.mockReturnValue(location as Location);
      vi.mocked(startOAuthConnection).mockResolvedValue({
        authorization_url: 'https://github.example.test/authorize', state: 'nonce', session_uri: 'opaque',
      });
      renderConnections();
      await userEvent.click(await screen.findByText('Personal account access (optional)'));
      await userEvent.click(await screen.findByRole('checkbox', { name: 'Include repository access' }));
      await userEvent.click(screen.getByRole('button', { name: 'Connect GitHub' }));
      expect(startOAuthConnection).toHaveBeenCalledExactlyOnceWith('github', false, false, true);
      expect(location.href).toBe('https://github.example.test/authorize');
      locationSpy.mockRestore();
    });

    it('offers to grant repository access to a connected GitHub account and reports it once granted (#8555)', async () => {
      const connected = { ...pointer, service: 'github', scopes: { oauth_scopes: ['read:user'] } };
      vi.mocked(listCredentials).mockResolvedValue([connected] as never);
      vi.mocked(startOAuthConnection).mockResolvedValue({
        authorization_url: 'https://github.example.test/authorize', state: 'nonce', session_uri: 'opaque',
      });
      const locationSpy = vi.spyOn(window, 'location', 'get');
      locationSpy.mockReturnValue({ ...window.location, href: '' } as Location);
      const { unmount } = renderConnections();
      await userEvent.click(await screen.findByText('Personal account access (optional)'));
      await userEvent.click(await screen.findByText('Connection details'));
      await userEvent.click(await screen.findByRole('button', { name: 'Grant repository access' }));
      expect(startOAuthConnection).toHaveBeenCalledExactlyOnceWith('github', false, false, true);
      unmount();
      vi.mocked(listCredentials).mockResolvedValue([{ ...connected, scopes: { oauth_scopes: ['read:user', 'repo', 'workflow'] } }] as never);
      renderConnections();
      await userEvent.click(await screen.findByText('Personal account access (optional)'));
      await userEvent.click(await screen.findByText('Connection details'));
      expect(await screen.findByText(/Repository access granted/)).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Grant repository access' })).not.toBeInTheDocument();
      locationSpy.mockRestore();
    });

    it('starts provider consent and keeps the opaque session in this browser tab', async () => {
      const locationSpy = vi.spyOn(window, 'location', 'get');
      const location = { ...window.location, href: '' };
      locationSpy.mockReturnValue(location as Location);
      vi.mocked(startOAuthConnection).mockResolvedValue({
        authorization_url: 'https://jira.example.com/authorize', state: 'nonce', session_uri: 'opaque',
      });
      renderConnections();
      await userEvent.click(await screen.findByRole('button', { name: 'Connect Atlassian (Jira)' }));
      expect(startOAuthConnection).toHaveBeenCalledWith('atlassian');
      expect(location.href).toBe('https://jira.example.com/authorize');
      expect(JSON.parse(window.sessionStorage.getItem('oauth_connection_pending')!)).toEqual({
        state: 'nonce', session_uri: 'opaque', service: 'jira',
      });
      locationSpy.mockRestore();
    });

    it('offers Slack write re-consent separately without disconnecting the read connection', async () => {
      vi.mocked(listCredentials).mockResolvedValue([{
        id: 'slack-read', scope: 'user', service: 'slack', credential_type: 'oauth_token',
        label: 'AgentCore OAuth', provider: 'agentcore-identity', agent_consent: true,
        scopes: { oauth_scopes: ['users:read'] },
      }] as never);
      const locationSpy = vi.spyOn(window, 'location', 'get');
      const location = { ...window.location, href: '' };
      locationSpy.mockReturnValue(location as Location);
      vi.mocked(startOAuthConnection).mockResolvedValue({
        authorization_url: 'https://slack.com/authorize', state: 'write-state', session_uri: 'write-session',
      });
      renderConnections();
      expect(await screen.findByRole('button', { name: 'Disconnect Slack' })).toBeInTheDocument();
      expect(screen.getByText('Scopes: users:read')).toBeInTheDocument();
      const slackCard = screen.getByRole('heading', { name: 'Slack' }).parentElement!.parentElement!;
      await userEvent.click(within(slackCard).getByText('Connection details'));
      await userEvent.click(screen.getByRole('button', { name: 'Re-consent Slack test-channel posting' }));
      expect(startOAuthConnection).toHaveBeenCalledExactlyOnceWith('slack', true);
      expect(disconnectOAuthConnection).not.toHaveBeenCalled();
      expect(JSON.parse(window.sessionStorage.getItem('oauth_connection_pending')!)).toEqual({
        state: 'write-state', session_uri: 'write-session', service: 'slack',
      });
      expect(location.href).toBe('https://slack.com/authorize');
      locationSpy.mockRestore();
    });

    it('lets users change account consent from Connections and preserves saved state on failure', async () => {
      vi.mocked(listCredentials).mockResolvedValue([pointer] as never);
      vi.mocked(setCredentialAgentConsent).mockResolvedValueOnce({ ...pointer, agent_consent: false } as never)
        .mockRejectedValueOnce(new Error('Could not save consent'));
      renderConnections();
      const toggle = await screen.findByRole('checkbox', { name: 'Allow agents to use Atlassian (Jira)' });
      expect(toggle).toBeChecked();
      await userEvent.click(toggle);
      await waitFor(() => expect(toggle).not.toBeChecked());
      expect(setCredentialAgentConsent).toHaveBeenCalledWith('pointer', false);
      await userEvent.click(toggle);
      await screen.findByText('Could not save consent');
      expect(toggle).not.toBeChecked();
    });

    it('finishes returned consent and reports connected only after the pointer is visible', async () => {
      window.sessionStorage.setItem('oauth_connection_pending', JSON.stringify({
        state: 'nonce', session_uri: 'opaque', service: 'jira',
      }));
      vi.mocked(listCredentials).mockResolvedValue([pointer] as never);
      renderConnections(['/settings/connections?oauth_consent=returned']);
      await waitFor(() => expect(completeOAuthConnection).toHaveBeenCalledWith('nonce', 'opaque'));
      expect(await screen.findByRole('button', { name: 'Disconnect Atlassian (Jira)' })).toBeInTheDocument();
      expect(await screen.findByText('Third-party account connected.')).toBeInTheDocument();
      expect(window.sessionStorage.getItem('oauth_connection_pending')).toBeNull();
    });

    it('returns completed Dev Box consent to the box', async () => {
      window.sessionStorage.setItem('oauth_connection_pending', JSON.stringify({
        state: 'nonce', session_uri: 'opaque', service: 'github', return_to: '/settings/dev-box',
      }));
      let finish!: () => void;
      vi.mocked(completeOAuthConnection).mockImplementation(() => new Promise<void>((resolve) => { finish = resolve; }));
      vi.mocked(listCredentials).mockResolvedValue([{
        ...pointer, service: 'github', scopes: { github_app_grant: { schema_version: 1, repository_access: true } },
      }] as never);
      render(<MemoryRouter initialEntries={['/settings/connections?oauth_consent=returned']}>
        <ToastProvider><Connections /><LocationProbe /></ToastProvider>
      </MemoryRouter>);
      await waitFor(() => expect(completeOAuthConnection).toHaveBeenCalledExactlyOnceWith('nonce', 'opaque'));
      expect(screen.getByTestId('current-path')).toHaveTextContent('/settings/connections');
      expect(listCredentials).not.toHaveBeenCalled();
      finish();
      await waitFor(() => expect(screen.getByTestId('current-path')).toHaveTextContent('/settings/dev-box'));
      expect(window.sessionStorage.getItem('oauth_connection_pending')).toBeNull();
    });

    it('does not return to the box on a rejected App callback despite a stale pointer', async () => {
      window.sessionStorage.setItem('oauth_connection_pending', JSON.stringify({
        state: 'nonce', session_uri: 'opaque', service: 'github', return_to: '/settings/dev-box',
      }));
      vi.mocked(completeOAuthConnection).mockRejectedValue(new Error('Consent rejected'));
      vi.mocked(listCredentials).mockResolvedValue([{ ...pointer, service: 'github' }] as never);
      render(<MemoryRouter initialEntries={['/settings/connections?oauth_consent=returned']}>
        <ToastProvider><Connections /><LocationProbe /></ToastProvider>
      </MemoryRouter>);
      expect(await screen.findByText('Consent rejected')).toBeInTheDocument();
      expect(screen.getByTestId('current-path')).toHaveTextContent('/settings/connections');
      expect(window.sessionStorage.getItem('oauth_connection_pending')).toBeNull();
    });

    it('does not follow an untrusted return destination', async () => {
      window.sessionStorage.setItem('oauth_connection_pending', JSON.stringify({
        state: 'nonce', session_uri: 'opaque', service: 'github', return_to: 'https://untrusted.example/elsewhere',
      }));
      vi.mocked(listCredentials).mockResolvedValue([{ ...pointer, service: 'github' }] as never);
      render(<MemoryRouter initialEntries={['/settings/connections?oauth_consent=returned']}>
        <ToastProvider><Connections /><LocationProbe /></ToastProvider>
      </MemoryRouter>);
      await waitFor(() => expect(completeOAuthConnection).toHaveBeenCalledExactlyOnceWith('nonce', 'opaque'));
      expect(screen.getByTestId('current-path')).toHaveTextContent('/settings/connections');
    });

    it('does not complete an unsolicited provider return', async () => {
      renderConnections(['/settings/connections?oauth_consent=returned']);
      expect(await screen.findByText(/Consent was cancelled or expired/)).toBeInTheDocument();
      expect(completeOAuthConnection).not.toHaveBeenCalled();
      expect(screen.queryByText('Third-party account connected.')).not.toBeInTheDocument();
    });

    it('completes a return only once when React replays mount effects', async () => {
      window.sessionStorage.setItem('oauth_connection_pending', JSON.stringify({
        state: 'nonce', session_uri: 'opaque', service: 'jira',
      }));
      vi.mocked(listCredentials).mockResolvedValue([pointer] as never);
      render(
        <StrictMode>
          <MemoryRouter initialEntries={['/settings/connections?oauth_consent=returned']}>
            <ToastProvider><Connections /></ToastProvider>
          </MemoryRouter>
        </StrictMode>,
      );
      expect(await screen.findByText('Third-party account connected.')).toBeInTheDocument();
      expect(completeOAuthConnection).toHaveBeenCalledTimes(1);
    });

    it('confirms disconnect and refreshes the pointer list', async () => {
      vi.mocked(listCredentials).mockResolvedValueOnce([pointer] as never).mockResolvedValueOnce([]);
      const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
      renderConnections();
      await userEvent.click(await screen.findByRole('button', { name: 'Disconnect Atlassian (Jira)' }));
      expect(disconnectOAuthConnection).toHaveBeenCalledWith('atlassian');
      expect(await screen.findByRole('button', { name: 'Connect Atlassian (Jira)' })).toBeInTheDocument();
      confirm.mockRestore();
    });

    it('keeps a cancelled disconnect connected and does not call the API', async () => {
      vi.mocked(listCredentials).mockResolvedValue([pointer] as never);
      const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
      renderConnections();
      await userEvent.click(await screen.findByRole('button', { name: 'Disconnect Atlassian (Jira)' }));
      expect(disconnectOAuthConnection).not.toHaveBeenCalled();
      confirm.mockRestore();
    });

    it('does not report a cancelled or failed consent as connected', async () => {
      window.sessionStorage.setItem('oauth_connection_pending', JSON.stringify({
        state: 'nonce', session_uri: 'opaque', service: 'jira',
      }));
      renderConnections(['/settings/connections?oauth_consent=error']);
      expect(await screen.findByText(/Consent was cancelled or expired/)).toBeInTheDocument();
      expect(completeOAuthConnection).not.toHaveBeenCalled();
      expect(window.sessionStorage.getItem('oauth_connection_pending')).toBeNull();
    });

    it('does not report success when completion fails or no pointer is returned', async () => {
      window.sessionStorage.setItem('oauth_connection_pending', JSON.stringify({
        state: 'nonce', session_uri: 'opaque', service: 'jira',
      }));
      vi.mocked(completeOAuthConnection).mockRejectedValue(new Error('Consent rejected'));
      renderConnections(['/settings/connections?oauth_consent=returned']);
      expect(await screen.findByText('Consent rejected')).toBeInTheDocument();
      expect(screen.queryByText('Third-party account connected.')).not.toBeInTheDocument();
    });

    it('keeps a failed return disconnected when completion produces no pointer', async () => {
      window.sessionStorage.setItem('oauth_connection_pending', JSON.stringify({
        state: 'nonce', session_uri: 'opaque', service: 'jira',
      }));
      renderConnections(['/settings/connections?oauth_consent=returned']);
      expect(await screen.findByText(/Connection not found after consent/)).toBeInTheDocument();
      expect(await screen.findByRole('button', { name: 'Connect Atlassian (Jira)' })).toBeInTheDocument();
      expect(screen.queryByText('Third-party account connected.')).not.toBeInTheDocument();
    });

    it('does not redirect when consent start fails', async () => {
      vi.mocked(startOAuthConnection).mockRejectedValue(new Error('Provider unavailable'));
      renderConnections();
      await userEvent.click(await screen.findByRole('button', { name: 'Connect Atlassian (Jira)' }));
      expect(await screen.findByText('Provider unavailable')).toBeInTheDocument();
      expect(window.sessionStorage.getItem('oauth_connection_pending')).toBeNull();
    });
  });

  describe('Install flow', () => {
    it('calls startGitHubInstall and redirects to install_url on button click', async () => {
      const user = userEvent.setup();
      const mockUrl = 'https://github.com/apps/adp-agent/installations/new?state=abc';
      mockStartGitHubInstall.mockResolvedValue({
        install_url: mockUrl,
        state_token: 'abc',
        expires_at: '2026-05-05T12:00:00Z',
      });

      // Mock window.location.href setter
      const locationHrefSpy = vi.spyOn(window, 'location', 'get');
      const mockLocation = { ...window.location, href: '' };
      locationHrefSpy.mockReturnValue(mockLocation as Location);

      renderConnections();

      await waitFor(() => {
        expect(screen.getByText('Install on GitHub')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Install on GitHub'));

      await waitFor(() => {
        expect(mockStartGitHubInstall).toHaveBeenCalledTimes(1);
      });
      expect(mockLocation.href).toBe(mockUrl);

      locationHrefSpy.mockRestore();
    });

    it('shows error toast when startGitHubInstall fails', async () => {
      const user = userEvent.setup();
      mockStartGitHubInstall.mockRejectedValue(new Error('Network error'));

      renderConnections();

      await waitFor(() => {
        expect(screen.getByText('Install on GitHub')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Install on GitHub'));

      await waitFor(() => {
        expect(screen.getByText('Network error')).toBeInTheDocument();
      });
    });
  });

  describe('Success callback (query param ?success=1)', () => {
    it('shows success toast when ?success=1 is present', async () => {
      renderConnections(['/settings/connections?success=1']);

      await waitFor(() => {
        expect(
          screen.getByText('GitHub connected! You can now trigger agents from this org.'),
        ).toBeInTheDocument();
      });
    });

    it('refetches connections list on success', async () => {
      renderConnections(['/settings/connections?success=1']);

      await waitFor(() => {
        // Initial load + refetch triggered by success param
        expect(mockListConnections).toHaveBeenCalled();
      });
    });
  });

  it('preserves the GitHub App manifest registration action and callback state', async () => {
    mockUseAuth.mockReturnValue({ user: { orgId: 'org-test' }, hasRole: () => true });
    mockGetGitHubAppStatus.mockResolvedValue({ registered: false });
    vi.mocked(startGitHubAppRegistration).mockResolvedValue({
      post_url: 'https://github.com/settings/apps/new', manifest: { name: 'ADP' }, state: 'registration-state',
    } as never);
    const submitted: { action: string; manifest: FormDataEntryValue | null; state: FormDataEntryValue | null }[] = [];
    const submit = vi.spyOn(HTMLFormElement.prototype, 'submit').mockImplementation(function(this: HTMLFormElement) {
      const data = new FormData(this);
      submitted.push({ action: this.action, manifest: data.get('manifest'), state: data.get('state') });
    });
    renderConnections();
    await userEvent.click(await screen.findByRole('button', { name: 'Create on GitHub' }));
    expect(submitted).toEqual([{ action: 'https://github.com/settings/apps/new', manifest: '{"name":"ADP"}', state: 'registration-state' }]);
    submit.mockRestore();
  });

  describe('App registered callback (query param ?github_app=registered)', () => {
    it('shows success toast when login is wired', async () => {
      renderConnections(['/settings/connections?github_app=registered']);

      await waitFor(() => {
        expect(screen.getByText('GitHub App registered successfully!')).toBeInTheDocument();
      });
    });

    it('shows a warning toast when login_enabled=false (Issue #2708)', async () => {
      renderConnections(['/settings/connections?github_app=registered&login_enabled=false']);

      await waitFor(() => {
        expect(
          screen.getByText(/"Sign in with GitHub" is not wired yet/i),
        ).toBeInTheDocument();
      });
    });
  });

  describe('Error callback (query params ?error=...&message=...)', () => {
    it('shows error toast with message from query param', async () => {
      renderConnections(['/settings/connections?error=expired_nonce&message=Token+expired']);

      await waitFor(() => {
        expect(screen.getByText('Token expired')).toBeInTheDocument();
      });
    });

    it('shows fallback error message when message param is missing', async () => {
      renderConnections(['/settings/connections?error=unknown_error']);

      await waitFor(() => {
        expect(
          screen.getByText('GitHub connection failed (unknown_error). Please try again.'),
        ).toBeInTheDocument();
      });
    });
  });

  it('uses the full workspace transition for the installation callback switch-back', async () => {
    vi.mocked(switchWorkspace).mockResolvedValue();
    renderConnections(['/settings/connections?success=1&installed=SOPHOS-IT&switched_from=home']);
    await userEvent.click(await screen.findByRole('button', { name: 'Switch back' }));
    expect(switchWorkspace).toHaveBeenCalledWith('home');
  });

  describe('Connection card rendering', () => {
    const mockConnection = {
      provider: 'github',
      installation_id: 12345,
      account_login: 'my-org',
      account_type: 'Organization',
      repository_selection: 'selected',
      repository_count: 5,
      installed_at: '2026-05-01T10:00:00Z',
      configure_url: 'https://github.com/organizations/my-org/settings/installations/12345',
    };

    beforeEach(() => {
      mockListConnections.mockResolvedValue({ connections: [mockConnection] });
    });

    it('uses the full token transition from a GitHub workspace card', async () => {
      mockListConnections.mockResolvedValue({ connections: [{ ...mockConnection, tenant_id: 'work', tenant_name: 'SOPHOS-IT', is_active_tenant: false }] });
      vi.mocked(switchWorkspace).mockResolvedValue();
      renderConnections();
      await userEvent.click(await screen.findByRole('button', { name: 'Switch to this workspace' }));
      expect(switchWorkspace).toHaveBeenCalledWith('work');
      expect(mockListConnections).toHaveBeenCalledTimes(1);
    });

    it('renders org name and installation ID', async () => {
      renderConnections();

      await waitFor(() => {
        expect(screen.getByText('my-org')).toBeInTheDocument();
        expect(screen.getByText(/Installation #12345/)).toBeInTheDocument();
      });
    });

    it('renders repository count', async () => {
      renderConnections();

      await waitFor(() => {
        expect(screen.getByText(/5 repos/)).toBeInTheDocument();
      });
    });

    it('shows "All repositories" when selection is all', async () => {
      mockListConnections.mockResolvedValue({
        connections: [{ ...mockConnection, repository_selection: 'all' }],
      });

      renderConnections();

      await waitFor(() => {
        expect(screen.getByText(/All repositories/)).toBeInTheDocument();
      });
    });

    it('renders Manage repositories link pointing to correct URL', async () => {
      renderConnections();

      await waitFor(() => {
        const link = screen.getByText(/Manage repositories/);
        expect(link).toBeInTheDocument();
        expect(link.closest('a')).toHaveAttribute('href', mockConnection.configure_url);
        expect(link.closest('a')).toHaveAttribute('target', '_blank');
      });
    });
  });

  describe('Disconnect flow', () => {
    const mockConnection = {
      provider: 'github',
      installation_id: 12345,
      account_login: 'my-org',
      account_type: 'Organization',
      repository_selection: 'selected',
      repository_count: 3,
      installed_at: '2026-05-01T10:00:00Z',
      configure_url: 'https://github.com/organizations/my-org/settings/installations/12345',
      can_manage: true,
    };

    beforeEach(() => {
      mockListConnections.mockResolvedValue({ connections: [mockConnection] });
      mockDeleteGitHubConnection.mockResolvedValue({
        deleted: true,
        installation_id: 12345,
      });
    });

    it('retains pending cleanup and warning until an authorized retry completes', async () => {
      const user = userEvent.setup();
      const warning = 'Local access is revoked. Retry to finish the pending cleanup or provider uninstall.';
      mockDeleteGitHubConnection.mockResolvedValue({
        deleted: true, installation_id: 12345, local_revoked: true,
        provider_revoked: false, residual: ['provider_uninstall'], warning,
      });
      renderConnections();
      await user.click(await screen.findByRole('button', { name: 'Disconnect' }));
      mockListConnections.mockResolvedValue({ connections: [{ ...mockConnection, revocation_pending: true }] });
      await user.click(screen.getByRole('button', { name: 'Confirm?' }));
      expect(await screen.findByText(warning)).toBeInTheDocument();
      expect(await screen.findByText('Access revoked · cleanup pending')).toBeInTheDocument();
      expect(screen.queryByRole('link', { name: /Manage repositories/ })).not.toBeInTheDocument();
      expect(screen.queryByText('GitHub installation disconnected.')).not.toBeInTheDocument();

      mockListConnections.mockResolvedValue({ connections: [] });
      mockDeleteGitHubConnection.mockResolvedValue({ deleted: true, installation_id: 12345, provider_revoked: true, residual: [] });
      await user.click(screen.getByRole('button', { name: 'Retry cleanup' }));
      await waitFor(() => expect(mockDeleteGitHubConnection).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(screen.queryByText('Access revoked · cleanup pending')).not.toBeInTheDocument());
    });

    it('reports local-only completion honestly', async () => {
      const user = userEvent.setup();
      mockDeleteGitHubConnection.mockResolvedValue({ deleted: true, installation_id: 12345, local_revoked: true, provider_revoked: false });
      renderConnections();
      await user.click(await screen.findByRole('button', { name: 'Disconnect' }));
      mockListConnections.mockResolvedValue({ connections: [] });
      await user.click(screen.getByRole('button', { name: 'Confirm?' }));
      expect(await screen.findByText('Local access revoked. The installation remains at GitHub.')).toBeInTheDocument();
    });

    it('shows Disconnect button on card', async () => {
      renderConnections();

      await waitFor(() => {
        expect(screen.getByText('Disconnect')).toBeInTheDocument();
      });
    });

    it('first click shows Confirm, second click calls deleteGitHubConnection', async () => {
      const user = userEvent.setup();

      renderConnections();

      await waitFor(() => {
        expect(screen.getByText('Disconnect')).toBeInTheDocument();
      });

      // First click — shows confirmation
      await user.click(screen.getByText('Disconnect'));
      expect(screen.getByText('Confirm?')).toBeInTheDocument();

      // After delete, the list should refresh with empty result
      mockListConnections.mockResolvedValue({ connections: [] });

      // Second click — performs delete
      await user.click(screen.getByText('Confirm?'));

      await waitFor(() => {
        expect(mockDeleteGitHubConnection).toHaveBeenCalledWith(12345);
      });
    });

    it('shows success toast after disconnect', async () => {
      const user = userEvent.setup();

      renderConnections();

      await waitFor(() => {
        expect(screen.getByText('Disconnect')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Disconnect'));
      await user.click(screen.getByText('Confirm?'));

      await waitFor(() => {
        expect(screen.getByText('GitHub installation disconnected.')).toBeInTheDocument();
      });
    });
  });

  describe('Manual registration warnings (Issue #3360)', () => {
    it('renders page-level warnings after successful manual registration', async () => {
      // Override useAuth to return platform admin
      mockUseAuth.mockReturnValue({
        user: { orgId: 'org-test' },
        hasRole: () => true,
      });

      // Initially the app is NOT registered (so the form is shown)
      mockGetGitHubAppStatus.mockResolvedValue({
        registered: false,
        app_slug: null,
        app_id: null,
        owner_type: null,
        created_at: null,
      });

      // After successful registration, status shows registered
      const warningMessages = [
        'Webhook URL mismatch: App has "https://old.example.com", deployment expects "https://new.example.com".',
        'Missing permissions: contents: write.',
      ];

      mockRegisterManualGitHubApp.mockResolvedValue({
        registered: true,
        app_id: '123456',
        app_slug: 'my-app',
        app_name: 'My App',
        login_enabled: true,
        warnings: warningMessages,
      });

      const user = userEvent.setup();
      renderConnections();

      // Wait for the manual registration expand button to appear
      await waitFor(() => {
        expect(screen.getByTestId('expand-manual-register')).toBeInTheDocument();
      });

      // Expand the manual registration form
      await user.click(screen.getByTestId('expand-manual-register'));

      // Fill in required fields
      const appIdInput = screen.getByLabelText(/App ID/i);
      const privateKeyInput = screen.getByLabelText(/Private Key/i);
      await user.type(appIdInput, '123456');
      await user.type(privateKeyInput, '-----BEGIN RSA PRIVATE KEY-----');

      // After submit, loadAppStatus will be called — mock it to return registered
      mockGetGitHubAppStatus.mockResolvedValue({
        registered: true,
        app_slug: 'my-app',
        app_id: '123456',
        owner_type: 'Organization',
        created_at: '2026-07-09T00:00:00Z',
      });

      // Submit the form
      const submitButton = screen.getByRole('button', { name: /Connect App/i });
      await user.click(submitButton);

      // Warnings should render at page level (persist after form unmounts)
      await waitFor(() => {
        expect(screen.getByText('Configuration warnings')).toBeInTheDocument();
      });

      // Verify individual warning messages are rendered
      for (const warning of warningMessages) {
        expect(screen.getByText(warning)).toBeInTheDocument();
      }
    });
  });
});
