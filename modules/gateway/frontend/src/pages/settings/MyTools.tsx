import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { useAuth } from '@/hooks/useAuth';
import { useFeatures } from '@/hooks/useFeatures';
import { getMyToolAccess } from '@/services/toolEntitlements';
import { getToolsConsent, setToolsConsent, setToolsConsentDefault, type ToolsConsent } from '@/services/credentials';
import { presentTool, toolStatus, type ToolStatus } from './toolPresentation';
import MyToolsViews from './MyToolsViews';
import ToolActivity from './ToolActivity';
import './myTools.css';

async function loadTools() {
  const [access, consent] = await Promise.all([
    getMyToolAccess(),
    getToolsConsent().catch((error: { status?: number }) => {
      if (error.status === 404) return null;
      throw error;
    }),
  ]);
  if (consent && access.policy_revision !== undefined && access.policy_revision !== consent.revision) {
    throw new Error('Tool access changed while loading. Refresh to see the latest settings.');
  }
  return { access, consent };
}

const filters: { id: 'all' | ToolStatus; label: string }[] = [
  { id: 'all', label: 'All tools' }, { id: 'available', label: 'Available' },
  { id: 'connection', label: 'Connection needed' }, { id: 'off', label: 'Disabled by you' },
  { id: 'restricted', label: 'Restricted' }, { id: 'unavailable', label: 'Unavailable' },
];

export default function MyTools() {
  const { user } = useAuth();
  const [params] = useSearchParams();
  // A workspace/account change discards local filters, notices and pending UI state.
  const key = `${user?.id}:${user?.orgId}:${user?.teamId}`;
  return params.get('tab') === 'activity' ? <ToolActivity key={key} /> : <ToolsWorkspace key={key} />;
}

function ToolsWorkspace() {
  const { user } = useAuth();
  const features = useFeatures();
  const [search, setSearch] = useState('');
  const [filter, setFilter] = useState<'all' | ToolStatus>('all');
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState('');
  const [saveError, setSaveError] = useState('');
  const query = useQuery({
    queryKey: ['my-tools', user?.id, user?.orgId, user?.teamId],
    queryFn: async () => {
      const result = await loadTools();
      if (result.access.tenant_id !== user?.orgId) throw new Error('Workspace changed. Refresh to check tool access.');
      return result;
    },
    enabled: !!user?.id && !!user.orgId,
    staleTime: 30_000, retry: false,
    refetchOnWindowFocus: !saving,
  });
  // A failed refresh must not leave an old green status or an editable stale policy.
  const snapshot = query.isError ? undefined : query.data;
  const consent = snapshot?.consent;
  const busy = saving || query.isFetching;
  const entries = (snapshot?.access.tools ?? []).map(tool => ({ ...tool, ...presentTool(tool.name), status: toolStatus(tool) }));
  const needle = search.trim().toLowerCase();
  const visible = entries.filter(tool => (filter === 'all' || tool.status.kind === filter)
    && `${tool.title} ${tool.description} ${tool.group} ${tool.name}`.toLowerCase().includes(needle));
  const groups = [...new Set(visible.map(tool => tool.group))].sort((a, b) => a.localeCompare(b));
  const available = entries.filter(tool => tool.status.kind === 'available').length;

  async function save(write: (current: ToolsConsent) => Promise<ToolsConsent>, message: string) {
    if (!consent || busy) return;
    setSaving(true); setNotice(''); setSaveError('');
    try {
      await write(consent);
      setNotice(message);
    } catch (error) {
      setSaveError((error as { status?: number }).status === 409
        ? 'Your settings changed elsewhere. We reloaded them; review the current choice before trying again.'
        : 'We could not confirm the change. Check the refreshed settings before trying again.');
    } finally {
      await query.refetch();
      setSaving(false);
    }
  }

  function toggle(name: string) {
    void save(current => {
      const enabled = current.consented_tools.includes(name);
      if (current.consent_mode === 'default') {
        const optOuts = current.opted_out_tools ?? [];
        return setToolsConsentDefault(enabled ? [...optOuts, name] : optOuts.filter(tool => tool !== name), current.revision);
      }
      return setToolsConsent(enabled ? current.consented_tools.filter(tool => tool !== name) : [...current.consented_tools, name], current.revision);
    }, `${presentTool(name).title} preference saved.`);
  }

  function changeMode() {
    void save(current => current.consent_mode === 'default'
      ? setToolsConsent(current.consented_tools, current.revision)
      : setToolsConsentDefault(current.allowed_tools.filter(tool => !current.consented_tools.includes(tool)), current.revision),
    'Tool preferences saved.');
  }

  return <div className="my-tools">
    <header className="my-tools-header">
      <div><h1>My Tools</h1><p>See what your agents can use in this workspace.</p></div>
      <button type="button" className="my-tools-button" disabled={busy} onClick={() => { setNotice(''); void query.refetch(); }}>
        {query.isFetching ? 'Checking access…' : 'Refresh access'}
      </button>
    </header>
    <MyToolsViews active="tools" />

    {query.isPending && <p role="status" className="my-tools-empty">Checking your tools and permissions…</p>}
    {query.isError && <div role="alert" className="my-tools-error">
      <strong>Tool access could not be checked.</strong><p>Refresh to try again. Your saved preferences have not been changed by this check.</p>
    </div>}
    {saveError && <p role="alert" className="my-tools-error">{saveError}</p>}
    {notice && <p role="status" className="my-tools-notice">{notice}</p>}

    {snapshot && <>
      <section aria-label="Access preferences" className="my-tools-preferences">
        <div><strong>{consent?.consent_mode === 'default' ? 'Following organization defaults' : consent ? 'You choose which tools are enabled' : 'Tools are managed by your organization'}</strong>
          <p>{consent?.consent_mode === 'default'
            ? 'New tools enabled by your organization are included automatically. You can switch individual tools off.'
            : 'Your organization sets access. Your preferences decide which permitted tools agents may use.'}</p></div>
        {consent && (consent.consent_mode === 'default' || consent.tenant_consent_default === 'granted') &&
          <button type="button" className="my-tools-text-button" disabled={busy} onClick={changeMode}>
            {consent.consent_mode === 'default' ? 'Choose tools individually' : 'Use organization defaults'}
          </button>}
      </section>

      <div className="my-tools-toolbar">
        <label className="my-tools-search"><span className="sr-only">Search tools</span>
          <input type="search" placeholder="Search tools or services…" value={search} onChange={event => setSearch(event.target.value)} />
        </label>
        <p aria-live="polite"><strong>{available}</strong> available <span>of {entries.length} tools</span></p>
      </div>
      <div className="my-tools-filters" role="group" aria-label="Filter tools by status">
        {filters.map(item => <button key={item.id} type="button" aria-pressed={filter === item.id} onClick={() => setFilter(item.id)}>
          {item.label} <span>{item.id === 'all' ? entries.length : entries.filter(tool => tool.status.kind === item.id).length}</span>
        </button>)}
      </div>

      {groups.map(group => <section key={group} className="my-tools-group" aria-label={group}>
        <header><h2>{group}</h2><p>{visible.find(tool => tool.group === group)?.groupDescription}</p></header>
        <ul className="my-tools-grid">
          {visible.filter(tool => tool.group === group).sort((a, b) => a.title.localeCompare(b.title)).map(tool => {
            const enabled = consent?.consented_tools.includes(tool.name) ?? false;
            const allowed = consent?.allowed_tools.includes(tool.name) ?? false;
            const restricted = ['tenant_disabled', 'team_disabled', 'not_allowed'].includes(tool.reason ?? '');
            const connection = tool.connection && features.connections ? `/settings/connections#${tool.connection}`
              : tool.family === 'credentials' && features.credentials ? '/settings/credentials' : null;
            return <li key={tool.name} className="my-tool-card">
              <div className="my-tool-card-heading"><h3>{tool.title}</h3>
                {allowed && !restricted && <label className="my-tool-switch" title={enabled ? 'Disable for your agents' : 'Enable for your agents'}>
                  <input type="checkbox" role="switch" checked={enabled} disabled={busy} onChange={() => toggle(tool.name)} aria-label={`Allow ${tool.title}`} />
                  <span aria-hidden="true" />
                </label>}
              </div>
              <p className="my-tool-description">{tool.description}</p>
              <div className="my-tool-status-row"><span className={`my-tool-status my-tool-status-${tool.status.kind}`}>
                <span aria-hidden="true" />{tool.status.label}
              </span>
                {tool.status.kind === 'connection' && connection && <Link to={connection}>Set up connection →</Link>}
              </div>
              {tool.status.kind !== 'available' && <p className="my-tool-explanation">{tool.status.explanation}</p>}
              <details className="my-tool-details"><summary>Tool details</summary><code>{tool.name}</code>
                {tool.status.kind === 'available' && <p>{tool.status.explanation}</p>}
              </details>
              <Link className="my-tool-activity-link" to={`/settings/tools?tab=activity&tool=${encodeURIComponent(tool.name)}`}>View activity</Link>
            </li>;
          })}
        </ul>
      </section>)}
      {visible.length === 0 && <div className="my-tools-empty" role="status">
        <h2>{entries.length ? 'No matching tools' : 'No tools to show yet'}</h2>
        <p>{entries.length ? 'Try another search or status filter.' : 'Tools will appear here when your organization makes them available.'}</p>
        {entries.length > 0 && <button type="button" className="my-tools-text-button" onClick={() => { setSearch(''); setFilter('all'); }}>Clear filters</button>}
      </div>}
      <p className="my-tools-footnote">Access is checked for your current workspace. Connections, usage limits and service availability are also checked when a tool runs.</p>
    </>}
  </div>;
}
