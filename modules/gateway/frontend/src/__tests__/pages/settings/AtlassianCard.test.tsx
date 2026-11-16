import { describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { AtlassianCard } from '@/pages/settings/components/AtlassianCard';
import type { AtlassianConnectionStatus } from '@/services/oauthConnections';

const siteId = '00000000-0000-4000-8000-000000000001';
const connected: AtlassianConnectionStatus = {
  status: 'ready', capabilities: { jira_writes: true },
  connection: { id: 'connection', revision: 'revision', sites: [siteId], selected_site_id: siteId,
    site_details: [{ id: siteId, name: 'Engineering', url: 'https://engineering.atlassian.net' }], jira_write_consent: false },
};
function props() { return { status: connected, loading: false, busy: false, isPlatformAdmin: true, onRefresh: vi.fn(), onConnect: vi.fn(), onSelectSite: vi.fn(), onDisconnect: vi.fn(), onPrepare: vi.fn(), sharedAccess: <label>Service account token<input type="password" /></label> }; }

describe('Atlassian connection card', () => {
  it('shows the site name and address, with a single next action for Jira writes', async () => {
    const p = props();
    const { container } = render(<AtlassianCard {...p} />);
    expect(screen.getByText('Engineering')).toBeVisible();
    expect(screen.getByText('engineering.atlassian.net')).toBeVisible();
    expect(container.textContent).not.toContain(siteId);
    expect(screen.queryByRole('combobox')).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Allow Jira changes' }));
    expect(p.onConnect).toHaveBeenCalledExactlyOnceWith('jira-writes');
    expect(p.onDisconnect).not.toHaveBeenCalled();
  });

  it('keeps personal and shared setup separate and supports keyboard tab navigation', async () => {
    const p = props();
    render(<AtlassianCard {...p} />);
    expect(screen.queryByLabelText('Service account token')).not.toBeInTheDocument();
    screen.getByRole('tab', { name: 'My account' }).focus();
    await userEvent.keyboard('{ArrowRight}');
    expect(screen.getByRole('tab', { name: 'Shared product access' })).toHaveFocus();
    expect(screen.getByLabelText('Service account token')).toBeVisible();
    expect(within(screen.getByRole('tabpanel')).queryByRole('button', { name: 'Allow Jira changes' })).not.toBeInTheDocument();
    await userEvent.type(screen.getByLabelText('Service account token'), 'unsaved-test-input');
    await userEvent.click(screen.getByRole('tab', { name: 'My account' }));
    await userEvent.click(screen.getByRole('tab', { name: 'Shared product access' }));
    expect(screen.getByLabelText('Service account token')).toHaveValue('unsaved-test-input');
    expect(p.onConnect).not.toHaveBeenCalled();
  });

  it('does not offer shared setup to a regular user', () => {
    render(<AtlassianCard {...props()} isPlatformAdmin={false} />);
    expect(screen.queryByRole('tablist')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Service account token')).not.toBeInTheDocument();
    expect(screen.getByText('Your Atlassian account')).toBeVisible();
  });

  it('does not request consent again or claim runtime readiness after approval', () => {
    render(<AtlassianCard {...props()} status={{ ...connected, connection: { ...connected.connection!, jira_write_consent: true } }} />);
    expect(screen.getByText('Consent approved')).toBeVisible();
    expect(screen.getByText(/Available actions also depend on workspace tool permissions/)).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Allow Jira changes' })).not.toBeInTheDocument();
  });

  it('keeps older connections usable without displaying or inventing site names', () => {
    const { container } = render(<AtlassianCard {...props()} status={{ ...connected, connection: { ...connected.connection!, site_details: undefined } }} />);
    expect(container.textContent).not.toContain(siteId);
    expect(screen.getByText('Your connected Atlassian site')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Allow Jira changes' })).toBeEnabled();
  });

  it('uses the internal ID when choosing between named sites', async () => {
    const p = props();
    render(<AtlassianCard {...p} status={{ ...connected, connection: { ...connected.connection!, selected_site_id: null, sites: [siteId, 'other-id'], site_details: [...connected.connection!.site_details!, { id: 'other-id', name: 'Support', url: 'https://support.atlassian.net' }] } }} />);
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Atlassian site' }), 'other-id');
    expect(p.onSelectSite).toHaveBeenCalledExactlyOnceWith('other-id');
    expect(screen.queryByRole('button', { name: 'Allow Jira changes' })).not.toBeInTheDocument();
  });
});
