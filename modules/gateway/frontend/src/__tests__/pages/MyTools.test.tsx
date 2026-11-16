import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import MyTools from '@/pages/settings/MyTools';
import { getMyToolAccess, type ToolAccessReport } from '@/services/toolEntitlements';
import { getToolsConsent, setToolsConsent, setToolsConsentDefault, type ToolsConsent } from '@/services/credentials';

const auth = vi.hoisted(() => ({ user: { id: 'owner', orgId: 'workspace', teamId: 'team' } }));
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => auth }));
vi.mock('@/hooks/useFeatures', () => ({ useFeatures: () => ({ connections: true, credentials: true }) }));
vi.mock('@/services/toolEntitlements', () => ({ getMyToolAccess: vi.fn() }));
vi.mock('@/services/credentials', () => ({ getToolsConsent: vi.fn(), setToolsConsent: vi.fn(), setToolsConsentDefault: vi.fn() }));

let consent: ToolsConsent;
let report: ToolAccessReport;

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const tree = () => <QueryClientProvider client={client}><MemoryRouter><MyTools /></MemoryRouter></QueryClientProvider>;
  return { ...render(tree()), tree };
}

function card(title: string) { return within(screen.getByRole('heading', { name: title, level: 3 }).closest('li')!); }

describe('My Tools', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    auth.user = { id: 'owner', orgId: 'workspace', teamId: 'team' };
    consent = {
      allowed_tools: ['websearch.answer', 'browser.start', 'slack.search', 'knowledge.search'],
      consented_tools: ['websearch.answer', 'slack.search', 'knowledge.search'],
      revision: 4, consent_mode: 'default', tenant_consent_default: 'granted', opted_out_tools: ['browser.start'],
    };
    report = {
      schema_version: '1.0', tenant_id: 'workspace', user_id: 'owner', team_id: 'team', policy_revision: 4,
      tools: [
        { name: 'websearch.answer', ready: true, reason: null, max_cost_usd: '0.01' },
        { name: 'browser.start', ready: false, reason: 'not_consented', max_cost_usd: null },
        { name: 'slack.search', ready: false, reason: 'disconnected', max_cost_usd: null },
        { name: 'knowledge.search', ready: true, reason: null, discovery_reason: 'catalogue_stale', max_cost_usd: '1' },
        { name: 'github.create_issue', ready: false, reason: 'tenant_disabled', max_cost_usd: null },
        { name: 'new_service.getRecentItems', ready: false, reason: 'new_failure_reason', max_cost_usd: null },
      ],
    };
    vi.mocked(getToolsConsent).mockImplementation(async () => structuredClone(consent));
    vi.mocked(getMyToolAccess).mockImplementation(async () => structuredClone(report));
  });

  it('shows friendly groups and distinguishes usable access from consent, stale discovery and restrictions', async () => {
    show();
    await screen.findByRole('heading', { name: 'Web Answer' });
    expect(screen.getByRole('region', { name: 'Web', exact: true })).toBeInTheDocument();
    expect(card('Web Answer').getByText('Available', { exact: true })).toBeVisible();
    expect(card('Search code & knowledge').getByText('Unavailable', { exact: true })).toBeVisible();
    expect(card('Open browser').getByText('Disabled by you', { exact: true })).toBeVisible();
    expect(card('Create issue').getByText('Restricted by organization')).toBeVisible();
    expect(card('Create issue').queryByRole('switch')).not.toBeInTheDocument();
    expect(card('Get Recent Items').getByText('Unavailable', { exact: true })).toBeVisible();
    expect(card('Search').getByRole('link', { name: 'Set up connection →' })).toHaveAttribute('href', '/settings/connections#slack');
  });

  it('searches friendly names and technical names, filters by status and clears empty results', async () => {
    const user = userEvent.setup(); show();
    await screen.findByRole('heading', { name: 'Web Answer' });
    await user.type(screen.getByRole('searchbox', { name: 'Search tools' }), 'websearch.answer');
    expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(1);
    await user.click(screen.getByRole('button', { name: 'Connection needed 1' }));
    expect(screen.getByText('No matching tools')).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Clear filters' }));
    expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(6);
    await user.click(screen.getByRole('button', { name: 'Available 1' }));
    expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(1);
  });

  it('changes only the selected opt-out and reads back actual availability', async () => {
    vi.mocked(setToolsConsentDefault).mockImplementationOnce(async (optOuts, revision) => {
      expect(optOuts).toEqual(['browser.start', 'websearch.answer']); expect(revision).toBe(4);
      consent = { ...consent, opted_out_tools: optOuts, consented_tools: ['slack.search', 'knowledge.search'], revision: 5 };
      report = { ...report, policy_revision: 5, tools: report.tools.map(tool => tool.name === 'websearch.answer' ? { ...tool, ready: false, reason: 'not_consented' } : tool) };
      return consent;
    });
    const user = userEvent.setup(); show();
    await user.click(await screen.findByRole('switch', { name: 'Allow Web Answer' }));
    await waitFor(() => expect(card('Web Answer').getByRole('switch')).not.toBeChecked());
    expect(card('Web Answer').getByText('Disabled by you', { exact: true })).toBeVisible();
    expect(setToolsConsent).not.toHaveBeenCalled();
    expect(getMyToolAccess).toHaveBeenCalledTimes(2);
  });

  it('preserves explicit consent choices and revision when enabling one tool', async () => {
    consent.consent_mode = 'explicit';
    vi.mocked(setToolsConsent).mockResolvedValueOnce({ ...consent, revision: 5 });
    const user = userEvent.setup(); show();
    await user.click(await screen.findByRole('switch', { name: 'Allow Open browser' }));
    await waitFor(() => expect(setToolsConsent).toHaveBeenCalledWith(['websearch.answer', 'slack.search', 'knowledge.search', 'browser.start'], 4));
    expect(setToolsConsentDefault).not.toHaveBeenCalled();
  });

  it('keeps switched-off tools off when moving to organization defaults', async () => {
    consent.consent_mode = 'explicit';
    vi.mocked(setToolsConsentDefault).mockResolvedValueOnce({ ...consent, consent_mode: 'default' });
    const user = userEvent.setup(); show();
    await user.click(await screen.findByRole('button', { name: 'Use organization defaults' }));
    await waitFor(() => expect(setToolsConsentDefault).toHaveBeenCalledWith(['browser.start'], 4));
  });

  it('does not offer defaults when the organization requires individual consent', async () => {
    consent.consent_mode = 'explicit'; consent.tenant_consent_default = 'explicit';
    show(); await screen.findByRole('heading', { name: 'Web Answer' });
    expect(screen.queryByRole('button', { name: 'Use organization defaults' })).not.toBeInTheDocument();
  });

  it('reloads a conflicting choice without silently resubmitting or claiming it was saved', async () => {
    vi.mocked(setToolsConsentDefault).mockRejectedValueOnce({ status: 409 });
    const user = userEvent.setup(); show();
    await user.click(await screen.findByRole('switch', { name: 'Allow Web Answer' }));
    await waitFor(() => expect(getMyToolAccess).toHaveBeenCalledTimes(2));
    expect(screen.getByRole('alert')).toHaveTextContent('changed elsewhere');
    expect(screen.getByRole('switch', { name: 'Allow Web Answer' })).toBeChecked();
    expect(setToolsConsentDefault).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('Web Answer preference saved.')).not.toBeInTheDocument();
  });

  it('withdraws stale availability and editing after a failed refresh, then recovers', async () => {
    const user = userEvent.setup(); show();
    await screen.findByRole('heading', { name: 'Web Answer' });
    vi.mocked(getMyToolAccess).mockRejectedValueOnce(new Error('unavailable'));
    await user.click(screen.getByRole('button', { name: 'Refresh access' }));
    await screen.findByRole('alert');
    expect(screen.queryByRole('switch')).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Web Answer' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Refresh access' }));
    await screen.findByRole('heading', { name: 'Web Answer' });
  });

  it('shows an empty workspace without requiring a saved user policy', async () => {
    report.tools = []; report.policy_revision = 0;
    vi.mocked(getToolsConsent).mockRejectedValueOnce({ status: 404 });
    show(); expect(await screen.findByText('No tools to show yet')).toBeVisible();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('refuses inconsistent revisions instead of combining old access with new consent', async () => {
    report.policy_revision = 8;
    show(); await screen.findByRole('alert');
    expect(screen.queryByRole('switch')).not.toBeInTheDocument();
  });

  it('does not retain another workspace tool list while the new workspace loads', async () => {
    const view = show(); await screen.findByRole('heading', { name: 'Web Answer' });
    auth.user = { ...auth.user, orgId: 'other-workspace' };
    vi.mocked(getMyToolAccess).mockImplementationOnce(() => new Promise(() => {}));
    view.rerender(view.tree());
    expect(screen.queryByRole('heading', { name: 'Web Answer' })).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('Checking your tools');
  });

  it('rejects a response for a different workspace', async () => {
    report.tenant_id = 'other-workspace';
    show(); await screen.findByRole('alert');
    expect(screen.queryByRole('heading', { name: 'Web Answer' })).not.toBeInTheDocument();
  });
});
