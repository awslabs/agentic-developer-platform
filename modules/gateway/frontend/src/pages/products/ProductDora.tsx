import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { useAuth } from '@/hooks/useAuth';
import { getSharedProductProfile, listSourceBindings, pipelineEnvironment } from '@/services/products';
import { doraNames, formatDora, getDoraReport } from '@/services/dora';
import type { DoraSubject } from '@/services/dora';
import { EventIcon, providerLabel, repositoryLabel } from './insightEventPresentation';
import { workspacePath } from './productWorkspaceNavigation';

const descriptions = {
  deployment_frequency: 'How often successful changes reach this environment.',
  lead_time_for_changes: 'Time from the linked commit to a successful deployment.',
  change_failure_rate: 'Share of mature deployments linked to a production incident.',
  failed_deployment_recovery_time: 'Time to restore service after a failed deployment.',
};

const reasons: Record<string, string> = {
  deployment_coverage_incomplete: 'Deployment collection does not cover the full reporting window.',
  commit_to_deployment_link_missing: 'Commit timestamps or links to deployments are missing.',
  no_eligible_changes: 'No changes with verified deployment links are available.',
  incident_coverage_incomplete: 'Incident coverage is incomplete; absence of incidents does not mean zero failures.',
  no_mature_deployments: 'No deployments have completed the seven-day failure observation window.',
  incident_recovery_incomplete: 'An incident has no verified recovery time.',
  no_recovered_incidents: 'No recovered incidents are available in this window.',
};

export default function ProductDora({ productId, projectId }: { productId: string; projectId: string }) {
  const { user } = useAuth();
  const [mappingId, setMappingId] = useState('');
  const profile = useQuery({ queryKey: ['dora-profile', user?.orgId, user?.id, productId],
    queryFn: () => getSharedProductProfile(productId), enabled: !!user, retry: false, gcTime: 0 });
  const [bindingId, setBindingId] = useState('');
  const [environment, setEnvironment] = useState('production');
  const [days, setDays] = useState(14);
  const [includeToday, setIncludeToday] = useState(true);
  const [requested, setRequested] = useState<{ subject: DoraSubject; environment: string; start: string; end: string } | null>(null);
  const bindings = useQuery({ queryKey: ['dora-bindings', user?.orgId, user?.id, productId, projectId],
    queryFn: () => listSourceBindings(productId, projectId), enabled: !!user, retry: false, gcTime: 0 });
  const eligible = bindings.data?.items.filter(item => item.selection?.kind === 'repository'
    && ['github', 'gitlab'].includes(item.selection.provider) && item.selection.connection_ref?.id
    && /^[1-9][0-9]*$/.test(item.selection.native_id) && ['healthy', 'degraded', 'unverified'].includes(item.status)) ?? [];
  const mappings = (profile.data?.delivery?.pipelines ?? []).filter(pipeline => pipeline.purpose === 'deployment' && profile.data && pipelineEnvironment(profile.data, pipeline)
    && profile.data?.resources.find(repo => repo.id === pipeline.repository_id)?.bindings.some(binding => eligible.some(item => item.id === binding.id)));
  const mapping = mappings.find(item => item.id === mappingId);
  const mappedRepository = profile.data?.resources.find(repo => repo.id === mapping?.repository_id);
  const mappedEnvironment = profile.data?.environments.find(env => env.id === mapping?.environment_id);
  const selected = eligible.find(item => mapping ? mappedRepository?.bindings.some(binding => binding.id === item.id) : item.id === bindingId)?.selection;
  const selectedEnvironment = mapping && profile.data ? pipelineEnvironment(profile.data, mapping) : environment;
  const repositoryName = (id: string) => {
    const binding = eligible.find(item => item.id === id);
    const resource = profile.data?.resources.find(item => item.bindings.some(value => value.id === id));
    return repositoryLabel(resource?.label || binding?.selection?.display_name || binding?.selection?.namespace) || `Repository ${binding?.selection?.native_id ?? ''}`;
  };
  const environmentGroups = [['production', 'Production'], ['development', 'Development'], ['test', 'Test'], ['staging', 'Staging'], ['other', 'Other']] as const;
  const result = useQuery({ queryKey: ['dora', user?.orgId, user?.id, productId, projectId, requested],
    queryFn: ({ signal }) => getDoraReport(productId, projectId, requested!.subject, requested!.environment,
      requested!.start, requested!.end, signal), enabled: !!user && !!requested, retry: false, gcTime: 0 });
  function read() {
    if (!selected?.connection_ref?.id || !selectedEnvironment.trim()) return;
    const end = new Date();
    if (!includeToday) end.setUTCHours(0, 0, 0, 0);
    const next = { subject: { source_connection_id: selected.connection_ref.id,
      source_system: selected.provider as 'github' | 'gitlab', source_scope: selected.native_id },
      environment: selectedEnvironment.trim(), start: new Date(end.getTime() - days * 86400000).toISOString(), end: end.toISOString() };
    if (JSON.stringify(requested) === JSON.stringify(next)) void result.refetch();
    else setRequested(next);
  }
  const errorCode = (result.error as { error?: { code?: string } } | null)?.error?.code;
  const status = (result.error as { status?: number } | null)?.status;
  const data = !result.isFetching && !result.isError ? result.data : undefined;
  return <section className="product-lifecycle insights-dora" aria-label="DORA metrics">
    <div><h3>Delivery performance</h3>
      <p className="product-muted">Select a deployment to understand shipping speed and reliability. Missing evidence is shown explicitly.</p></div>
    {(profile.isPending || bindings.isPending) && <p role="status">Loading repositories and deployment settings…</p>}
    {profile.isError && <div role="alert">Saved deployment settings could not be loaded. You can select a repository manually.
      <button className="product-action-link" onClick={() => void profile.refetch()}>Retry deployment settings</button></div>}
    <form className="insights-filter-panel" onSubmit={event => { event.preventDefault(); read(); }}>
      <div className="insights-filter-grid">
      {!!mappings.length && <label className="insights-filter-wide">Saved deployment <select value={mappingId} onChange={event => { setMappingId(event.target.value); setRequested(null); }}>
        <option value="">Choose a deployment or select manually below</option>
        {environmentGroups.map(([kind, label]) => {
          const items = mappings.filter(item => (profile.data?.environments.find(env => env.id === item.environment_id)?.environment_class ?? 'other') === kind);
          return items.length ? <optgroup key={kind} label={label}>{items.map(item => <option key={item.id} value={item.id}>{item.name} → {profile.data?.environments.find(env => env.id === item.environment_id)?.name}</option>)}</optgroup> : null;
        })}
      </select></label>}
      {mapping ? <p className="product-muted insights-filter-wide">Using Product profile: {repositoryLabel(mappedRepository?.label)} → {mappedEnvironment?.name}{mappedEnvironment?.environment_class === 'production' ? ' (Production)' : ''}. Metrics still require verified deployment evidence.</p> : <>
        <label>Repository <select value={bindingId} onChange={event => { setBindingId(event.target.value); setRequested(null); }}>
          <option value="">Select a repository</option>{eligible.map(item => <option value={item.id} key={item.id}>
            {providerLabel(item.selection!.provider)} · {repositoryName(item.id)}
          </option>)}</select></label>
        <div><label>Deployment environment <input aria-describedby="dora-environment-hint" value={environment} placeholder="Environment name from your pipeline" onChange={event => { setEnvironment(event.target.value); setRequested(null); }} /></label>
          <p id="dora-environment-hint" className="product-muted">Use the exact environment name reported by the deployment.</p></div>
      </>}
      <label>Reporting window <select value={days} onChange={event => { setDays(Number(event.target.value)); setRequested(null); }}>
        <option value={7}>Last 7 days</option><option value={14}>Last 14 days</option><option value={30}>Last 30 days</option>
      </select></label>
      <div className="insights-window-option"><label><input type="checkbox" checked={includeToday} onChange={event => { setIncludeToday(event.target.checked); setRequested(null); }} /> Include activity through now</label>
        <p className="product-muted">{includeToday ? 'Includes today; values can change as evidence arrives.' : 'Complete days ending at midnight UTC.'}</p></div>
      </div>
      <div className="insights-toolbar"><button className="product-primary" type="submit" disabled={!selected || !selectedEnvironment.trim() || result.isFetching}>Read DORA metrics</button>
        <Link className="product-action-link" to={`${workspacePath(productId, projectId, 'profile')}#product-environments`}>Manage deployment settings</Link></div>
    </form>
    {bindings.isSuccess && !eligible.length && <div className="insights-empty-state"><h4>No connected repositories</h4><p>Connect a GitHub or GitLab repository to this project to read its delivery metrics.</p>
      <Link to={`${workspacePath(productId, projectId, 'profile')}#product-connections`}>Review source connections</Link></div>}
    {bindings.isError && <div role="alert">Repository connections are unavailable. <button className="product-action-link" onClick={() => void bindings.refetch()}>Retry repositories</button></div>}
    {!requested && !!eligible.length && <p className="product-muted">Choose a saved deployment, or a repository and environment, then read its metrics.</p>}
    {requested && result.isFetching && <p role="status">Reading deployment evidence…</p>}
    {requested && result.isError && <div role="alert"><p>{status === 403 ? 'Repository access denied.'
      : errorCode === 'snapshot_changed' ? 'New evidence arrived while this report was loading. Retry to read the latest snapshot.'
        : errorCode === 'metric_snapshot_incomplete' ? 'The published metric snapshot is incomplete. Review collection status before retrying.'
          : errorCode === 'reader_deadline' ? 'Reading deployment evidence took too long. Retry metrics in a moment.'
            : status === 409 ? 'A complete metric snapshot is not published yet.'
        : 'DORA evidence is unavailable. Check source collection and try again.'}</p>
      <div className="insights-toolbar"><button className="product-action-link" onClick={() => void result.refetch()}>Retry metrics</button>
        <Link className="product-action-link" to={`${workspacePath(productId, projectId, 'insights')}?view=events&collection=1`}>Check collection</Link></div></div>}
    {data && <>
      <div className="insights-metric-summary">
        <strong>{data.production_qualified ? 'Production metrics' : 'Environment measurements'}</strong>
        <p>{data.coverage === 'complete' ? 'Complete coverage' : 'Partial coverage'} · {data.observed_deployments} observed deployments · {data.successful_deployments} successful</p>
        {!data.production_qualified && <p className="product-muted">This environment has no qualified production population. These values are not production DORA scores.</p>}
      </div>
      <dl className="insights-metric-grid">{Object.entries(doraNames).map(([key, name]) => {
        const metric = data.metrics[key as keyof typeof doraNames];
        return <div className="insights-metric-card" key={key}><dt><EventIcon type={key === 'deployment_frequency' ? 'deployment' : key === 'change_failure_rate' ? 'incident' : 'pipeline_run'} />{name}</dt>
          <dd><strong className="insights-metric-value">{formatDora(metric)}</strong>
            <p className="product-muted">{descriptions[key as keyof typeof descriptions]}</p>
            <p className="product-muted">Sample size: {metric.sample_size}</p>
            {metric.reasons.map(reason => <p className="insights-metric-reason" key={reason}>{reasons[reason] ?? reason.replace(/_/g, ' ')}</p>)}
          </dd></div>;
      })}</dl>
      <details className="insights-feed-details"><summary>How these metrics are calculated</summary>
        <p>Lead time samples the commit identified by each deployed revision; intervening commits are not inferred.</p>
        <p>Change failure rate uses a seven-day observation window and causal incident links. Pipeline failures alone do not count as failed production changes.</p></details>
      <details className="insights-feed-details"><summary>Evidence and freshness</summary>
        <p>Published: {data.published_at ? new Date(data.published_at).toLocaleString() : 'Unknown'}</p>
        <p>Reporting window: {new Date(data.window.start).toLocaleString()} — {new Date(data.window.end).toLocaleString()}</p>
        <p>Dataset: {data.dataset_version}</p>
        {data.evidence.length ? <ul>{data.evidence.map(row => <li key={`${row.record_id}:${row.record_revision}`}>{row.record_id} · {row.record_revision}</li>)}</ul> : <p>No evidence references are included in this report.</p>}
      </details>
    </>}
  </section>;
}
