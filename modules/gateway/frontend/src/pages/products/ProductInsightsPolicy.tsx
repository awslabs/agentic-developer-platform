import { useEffect, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { Button } from '@/components/ui';
import { LineIcon } from '@/components/ui/LineIcon';
import { ProviderIcon } from '@/components/ui/ProviderIcon';
import { getInsightSourcesStatus, type InsightSourcesStatus } from '@/services/insightsEvents';
import { repositoryLabel } from './insightEventPresentation';
import { getInsightsPolicy, putInsightsPolicy, type ExternalInsightsFeedSelection, type InsightsFeedSelection, type InsightsPolicy, type ProfileResource } from '@/services/products';

type Draft = Pick<InsightsPolicy, 'enabled' | 'feeds' | 'interval_seconds'>;

const feedNames = { github: 'GitHub', gitlab: 'GitLab', jira: 'Jira' };
const modeNames: Record<string, string> = { 'repository.story_history.v1': 'Issues and pull requests', 'pipeline.runs.v1': 'CI pipelines', 'repository.deployments.v1': 'Deployments', 'backlog.issue_snapshot.v1': 'Backlog', 'adp.delivery': 'Delivery activity', 'adp.usage': 'Agent usage and cost' };
const attentionStates: Record<string, string> = { authorization_required: 'access needs attention', unavailable: 'collection failed', unsupported: 'update collection settings', not_configured: 'source needs connecting', delayed: 'collection is delayed' };
const noResources: ProfileResource[] = [];
const feedModes: Record<ExternalInsightsFeedSelection['feed'], NonNullable<ExternalInsightsFeedSelection['mode']>[]> = {
  github: ['repository.story_history.v1', 'pipeline.runs.v1', 'repository.deployments.v1'],
  gitlab: ['repository.story_history.v1', 'pipeline.runs.v1', 'repository.deployments.v1'],
  jira: ['backlog.issue_snapshot.v1'],
};
const sameFeed = (left: InsightsFeedSelection, right: InsightsFeedSelection) => left.feed === right.feed && left.mode === right.mode && (left.feed === 'adp' || (right.feed !== 'adp' && left.binding_id === right.binding_id));
const gapMessages: Record<string, string> = {
  source_unlinked: 'Source is no longer linked to this Project.',
  source_changed: 'Source generation changed; select the current source again.',
  source_not_ready: 'Source needs verification before collection.',
  credential_or_scope_unavailable: 'Credential or source access is unavailable; reconnect or grant access.',
};

export default function ProductInsightsPolicy({ productId, projectId, canEdit = false, resources = noResources }: { productId: string; projectId: string; canEdit?: boolean; resources?: ProfileResource[] }) {
  const [policy, setPolicy] = useState<InsightsPolicy | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<InsightSourcesStatus | null>(null);
  const [statusError, setStatusError] = useState(false);
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setStatus(null); setStatusError(false);
    void getInsightSourcesStatus(productId, projectId, controller.signal).then(result => {
      if (!controller.signal.aborted) setStatus(result);
    }).catch(() => { if (!controller.signal.aborted) setStatusError(true); });
    return () => controller.abort();
  }, [productId, projectId, refresh]);

  useEffect(() => {
    let active = true;
    setPolicy(null); setDraft(null); setError(''); setMessage('');
    if (!canEdit) return;
    void getInsightsPolicy(productId, projectId).then(result => {
      if (active) { setPolicy(result); setDraft({ enabled: result.enabled, feeds: result.feeds, interval_seconds: result.interval_seconds }); }
    }).catch(() => { if (active) setError('Insights policy is unavailable. Check Product ownership and try again.'); });
    return () => { active = false; };
  }, [productId, projectId, canEdit]);

  function toggleFeed(source: InsightsFeedSelection) {
    if (!draft) return;
    const selected = draft.feeds.some(feed => sameFeed(feed, source));
    setDraft({ ...draft, feeds: selected ? draft.feeds.filter(feed => !sameFeed(feed, source)) : [
      ...draft.feeds, source.feed === 'adp' ? { feed: source.feed, mode: source.mode } : { feed: source.feed, binding_id: source.binding_id, binding_generation: source.binding_generation, ...(source.mode ? { mode: source.mode } : {}) },
    ] });
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canEdit || !draft || !policy || saving) return;
    setSaving(true); setError(''); setMessage('');
    try {
      const latest = await putInsightsPolicy(productId, projectId, { ...draft, expected_revision: policy.revision });
      setPolicy(latest); setDraft({ enabled: latest.enabled, feeds: latest.feeds, interval_seconds: latest.interval_seconds });
      setMessage('Collection settings saved.'); setRefresh(value => value + 1);
    } catch (failure) {
      if ((failure as { status?: number }).status === 409) {
        const latest = await getInsightsPolicy(productId, projectId).catch(() => null);
        if (latest) { setPolicy(latest); setDraft({ enabled: latest.enabled, feeds: latest.feeds, interval_seconds: latest.interval_seconds }); setRefresh(value => value + 1); }
        setError('Insights policy or source changed. Review the current settings before saving again.');
      } else {
        setError('Could not save Insights policy. Check your access and try again.');
      }
    } finally { setSaving(false); }
  }

  const insightsUrl = `/products/${encodeURIComponent(productId)}/projects/${encodeURIComponent(projectId)}/insights`;
  const collectionUrl = `${insightsUrl}?view=events&collection=1#insights-collection-details`;
  const sourceName = (feed: string, bindingId: string | null) => {
    const resource = resources.find(item => item.provider === feed && item.bindings.some(binding => binding.id === bindingId && binding.project_id === projectId));
    return repositoryLabel(resource?.label) ?? (feed === 'adp' ? 'ADP activity' : `${feedNames[feed as keyof typeof feedNames] ?? 'Connected'} source`);
  };
  const reported = status?.sources ?? [];
  const issues = reported.filter(source => attentionStates[source.state]);
  const issueGroups = new Map<string, { name: string; reason: string; modes: Set<string> }>();
  for (const source of issues) {
    const key = `${source.feed}:${source.binding_id ?? 'hidden'}:${source.state}`;
    const group = issueGroups.get(key) ?? { name: sourceName(source.feed, source.binding_id), reason: attentionStates[source.state], modes: new Set<string>() };
    group.modes.add(modeNames[source.mode] ?? 'Activity'); issueGroups.set(key, group);
  }
  const enabled = status?.enabled;
  const activity = reported.filter(source => source.feed !== 'adp');
  const stateLabel = statusError ? 'Collection status unavailable' : !status ? 'Checking collection…' : !enabled ? 'Collection off'
    : !reported.length ? 'No activity selected' : issues.length ? 'Needs attention'
    : activity.some(source => source.state === 'publication_pending') ? 'Processing collected activity'
    : activity.some(source => source.state === 'backfilling') ? 'Collecting activity'
    : activity.length > 0 && activity.every(source => source.state === 'current') ? 'Collection up to date' : 'Collection enabled';
  const repositories = new Set(reported.filter(source => ['github', 'gitlab'].includes(source.feed) && source.binding_id).map(source => source.binding_id));
  const hiddenRepositories = reported.some(source => ['github', 'gitlab'].includes(source.feed) && !source.binding_id);
  const lastCollected = reported.map(source => source.collected_at).filter((value): value is string => !!value && Number.isFinite(Date.parse(value))).sort((a, b) => Date.parse(b) - Date.parse(a))[0];

  return <section className="blueprint-card product-card space-y-3" aria-label="Engineering Insights collection">
    <div className="product-section-heading"><div><h2 className="product-delivery-icon-label"><LineIcon><path d="M4 19V9m5 10V5m5 14v-7m5 7V3" /></LineIcon>Engineering Insights</h2>
      <p className="product-muted">Automatically collect this project's delivery activity for traceability and metrics.</p></div>
      <Link className="product-text-button" to={insightsUrl}>View Insights</Link>
    </div>
    <p className="product-insights-collection-state" role="status"><strong>{stateLabel}</strong>{enabled && hiddenRepositories && <span> · Repository feeds configured</span>}{enabled && !hiddenRepositories && repositories.size > 0 && <span> · {repositories.size} {repositories.size === 1 ? 'repository' : 'repositories'} configured</span>}{enabled && reported.some(source => source.feed === 'adp') && <span> · ADP activity enabled</span>}{enabled && reported.some(source => source.feed === 'jira') && <span> · Backlog enabled</span>}</p>
    {enabled && <p className="product-muted">{lastCollected ? <>Latest reported collection: <time dateTime={lastCollected}>{new Date(lastCollected).toLocaleString()}</time>. Coverage varies by source.</> : 'Collection time is not reported yet.'}</p>}
    {status && !enabled && <p className="product-muted">Automatic collection is off for this project. Existing Insights remain available.</p>}
    {enabled && issueGroups.size > 0 && <div className="product-insights-collection-issues"><ul>{[...issueGroups.values()].slice(0, 3).map((issue, index) => <li key={index}><strong>{issue.name}</strong> · {[...issue.modes].join(', ')} — {issue.reason}.</li>)}</ul>
      {issueGroups.size > 3 && <p>{issueGroups.size - 3} more source issues.</p>}
      <Link className="product-text-button" to={collectionUrl}>Review collection details</Link>
    </div>}
    {statusError && <p className="product-muted">Collection health could not be checked. <button type="button" className="product-text-button" onClick={() => setRefresh(value => value + 1)}>Retry status</button></p>}
    {canEdit && <details className="product-profile-more"><summary>Collection settings</summary>
      <p className="product-muted">Choose activity for this project. Changes apply when you save.</p>
      {error && <p role="alert">{error}</p>}
      {message && <p role="status">{message}</p>}
      {!policy && !error && <p>Loading settings…</p>}
      {draft && policy && <form className="space-y-3" onSubmit={event => void save(event)}>
        <label className="flex gap-2"><input type="checkbox" checked={draft.enabled} disabled={saving} onChange={event => setDraft({ ...draft, enabled: event.target.checked })} />Enable automatic collection</label>
        <fieldset disabled={saving}><legend>ADP activity</legend>
          {([{ feed: 'adp', mode: 'adp.delivery' }, { feed: 'adp', mode: 'adp.usage' }] as const).map(feed => <label className="flex gap-2" key={feed.mode}>
            <input type="checkbox" checked={draft.feeds.some(selected => sameFeed(selected, feed))} onChange={() => toggleFeed(feed)} />
            {feed.mode === 'adp.delivery' ? 'Delivery activity — flows, agents and merge requests' : 'Agent usage and cost'}
          </label>)}
        </fieldset>
        {policy.sources.length === 0 && <p className="product-muted">No repository or backlog sources are linked. Add them in the Product Profile.</p>}
        {policy.sources.map(source => <fieldset className="product-insights-source-settings" disabled={saving} key={source.binding_id}>
          <legend className="product-delivery-icon-label"><ProviderIcon provider={source.feed} className="h-4 w-4 shrink-0" />{sourceName(source.feed, source.binding_id)}</legend>
          <p className="product-muted">{feedNames[source.feed]} · {source.status === 'healthy' ? 'Connected' : 'Connection needs attention'}</p>
          {feedModes[source.feed].map(mode => <label className="flex gap-2" key={mode}>
            <input type="checkbox" checked={draft.feeds.some(feed => sameFeed(feed, { ...source, mode }))} onChange={() => toggleFeed({ ...source, mode })} />{modeNames[mode]}
          </label>)}
        </fieldset>)}
        {draft.feeds.filter((feed): feed is ExternalInsightsFeedSelection => feed.feed !== 'adp').filter(feed => !policy.sources.some(source => source.binding_id === feed.binding_id && source.feed === feed.feed && feed.mode !== undefined)).map(feed =>
          <label className="flex gap-2" key={`${feed.binding_id}:${feed.mode ?? 'legacy'}`}>
            <input type="checkbox" checked disabled={saving} onChange={() => toggleFeed(feed)} />
            {sourceName(feed.feed, feed.binding_id)} · {feed.mode ? modeNames[feed.mode] : 'Previous selection'} (no longer available; deselect before saving)
          </label>)}
        <label className="block">Check for new activity every (minutes)
          <input className="product-profile-input" type="number" min="5" max="15" step="any" required disabled={saving} value={draft.interval_seconds / 60}
            onChange={event => setDraft({ ...draft, interval_seconds: Math.round(Number(event.target.value) * 60) })} />
        </label>
        {policy.setup_gaps.length > 0 && <div role="status"><strong>Setup needed</strong><ul>
          {[...new Map(policy.setup_gaps.map(gap => [gap.binding_id, gap])).values()].map(gap => <li key={gap.binding_id}>{sourceName(policy.sources.find(source => source.binding_id === gap.binding_id)?.feed ?? policy.feeds.find(feed => feed.feed !== 'adp' && feed.binding_id === gap.binding_id)?.feed ?? '', gap.binding_id)}: {gapMessages[gap.reason] ?? 'Source needs attention before collection.'}</li>)}
        </ul></div>}
        <Button type="submit" disabled={saving}>Save collection settings</Button>
      </form>}
    </details>}
  </section>;
}
