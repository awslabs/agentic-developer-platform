import { useEffect, useState, type FormEvent } from 'react';
import { Button } from '@/components/ui';
import { getInsightsPolicy, putInsightsPolicy, type ExternalInsightsFeedSelection, type InsightsFeedSelection, type InsightsPolicy } from '@/services/products';

type Draft = Pick<InsightsPolicy, 'enabled' | 'feeds' | 'interval_seconds'>;

const feedNames = { github: 'GitHub', gitlab: 'GitLab', jira: 'Jira' };
const modeNames = { 'repository.story_history.v1': 'story history', 'pipeline.runs.v1': 'pipelines', 'repository.deployments.v1': 'deployments', 'backlog.issue_snapshot.v1': 'backlog' };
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

export default function ProductInsightsPolicy({ productId, projectId }: { productId: string; projectId: string }) {
  const [policy, setPolicy] = useState<InsightsPolicy | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let active = true;
    setPolicy(null); setDraft(null); setError(''); setMessage('');
    void getInsightsPolicy(productId, projectId).then(result => {
      if (active) { setPolicy(result); setDraft({ enabled: result.enabled, feeds: result.feeds, interval_seconds: result.interval_seconds }); }
    }).catch(() => { if (active) setError('Insights policy is unavailable. Check Product ownership and try again.'); });
    return () => { active = false; };
  }, [productId, projectId]);

  function toggleFeed(source: InsightsFeedSelection) {
    if (!draft) return;
    const selected = draft.feeds.some(feed => sameFeed(feed, source));
    setDraft({ ...draft, feeds: selected ? draft.feeds.filter(feed => !sameFeed(feed, source)) : [
      ...draft.feeds, source.feed === 'adp' ? { feed: source.feed, mode: source.mode } : { feed: source.feed, binding_id: source.binding_id, binding_generation: source.binding_generation, ...(source.mode ? { mode: source.mode } : {}) },
    ] });
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!draft || !policy || saving) return;
    setSaving(true); setError(''); setMessage('');
    try {
      const latest = await putInsightsPolicy(productId, projectId, { ...draft, expected_revision: policy.revision });
      setPolicy(latest); setDraft({ enabled: latest.enabled, feeds: latest.feeds, interval_seconds: latest.interval_seconds });
      setMessage('Insights policy saved.');
    } catch (failure) {
      if ((failure as { status?: number }).status === 409) {
        const latest = await getInsightsPolicy(productId, projectId).catch(() => null);
        if (latest) { setPolicy(latest); setDraft({ enabled: latest.enabled, feeds: latest.feeds, interval_seconds: latest.interval_seconds }); }
        setError('Insights policy or source changed. Review the current settings before saving again.');
      } else {
        setError('Could not save Insights policy. Check your access and try again.');
      }
    } finally { setSaving(false); }
  }

  return <section className="blueprint-card product-card space-y-3" aria-label="Continuous Insights">
    <h2>Continuous Insights</h2>
    <p className="product-muted">Choose the evidence to collect for this Project. Delivery activity connects stories to flow steps, agent work and merge requests; repository feeds add CI and deployments.</p>
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    {draft && policy && <form className="space-y-3" onSubmit={event => void save(event)}>
      <label className="flex gap-2"><input type="checkbox" checked={draft.enabled} disabled={saving} onChange={event => setDraft({ ...draft, enabled: event.target.checked })} />Enable continuous Insights</label>
      <fieldset disabled={saving}><legend>ADP activity</legend>
        {([{ feed: 'adp', mode: 'adp.delivery' }, { feed: 'adp', mode: 'adp.usage' }] as const).map(feed => <label className="flex gap-2" key={feed.mode}>
          <input type="checkbox" checked={draft.feeds.some(selected => sameFeed(selected, feed))} onChange={() => toggleFeed(feed)} />
          {feed.mode === 'adp.delivery' ? 'Delivery activity — flows, agents and merge requests' : 'Agent usage and cost'}
        </label>)}
      </fieldset>
      <fieldset disabled={saving}><legend>Repository and backlog feeds</legend>
        {policy.sources.length === 0 && <p className="product-muted">No supported sources are linked. Set up and verify a GitHub, GitLab or Jira connection first.</p>}
        {policy.sources.flatMap(source => feedModes[source.feed].map(mode => ({ ...source, mode }))).map(source => <label className="flex gap-2" key={`${source.binding_id}:${source.mode}`}>
          <input type="checkbox" checked={draft.feeds.some(feed => sameFeed(feed, source))} onChange={() => toggleFeed(source)} />
          {feedNames[source.feed]} {source.mode ? modeNames[source.mode] : ''} · {source.binding_id} ({source.status === 'healthy' ? 'ready' : 'needs verification'})
        </label>)}
        {draft.feeds.filter((feed): feed is ExternalInsightsFeedSelection => feed.feed !== 'adp').filter(feed => !policy.sources.some(source => source.binding_id === feed.binding_id && source.feed === feed.feed && feed.mode !== undefined)).map(feed =>
          <label className="flex gap-2" key={`${feed.binding_id}:${feed.mode ?? 'legacy'}`}>
            <input type="checkbox" checked onChange={() => toggleFeed(feed)} />
            {feedNames[feed.feed]} {feed.mode ? modeNames[feed.mode] : ''} · {feed.binding_id} (no longer available; deselect before saving)
          </label>)}
      </fieldset>
      <label className="block">Collection interval (seconds)
        <input className="product-profile-input" type="number" min="300" max="900" required disabled={saving} value={draft.interval_seconds}
          onChange={event => setDraft({ ...draft, interval_seconds: Number(event.target.value) })} />
      </label>
      {policy.setup_gaps.length > 0 && <div role="status"><strong>Setup needed</strong><ul>
        {policy.setup_gaps.map(gap => <li key={gap.binding_id}>{gap.binding_id}: {gapMessages[gap.reason] ?? 'Source needs attention before collection.'}</li>)}
      </ul></div>}
      <Button type="submit" disabled={saving}>Save Insights policy</Button>
    </form>}
  </section>;
}
