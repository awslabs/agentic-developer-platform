import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { useAuth } from '@/hooks/useAuth';
import { getSharedProductProfile, listSourceBindings, pipelineEnvironment } from '@/services/products';
import { doraNames, formatDora, getDoraReport } from '@/services/dora';
import type { DoraSubject } from '@/services/dora';
import { workspacePath } from './productWorkspaceNavigation';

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
  const result = useQuery({ queryKey: ['dora', user?.orgId, user?.id, productId, projectId, requested],
    queryFn: ({ signal }) => getDoraReport(productId, projectId, requested!.subject, requested!.environment,
      requested!.start, requested!.end, signal), enabled: !!user && !!requested, retry: false, gcTime: 0 });
  function read() {
    if (!selected?.connection_ref?.id || !selectedEnvironment.trim()) return;
    const end = new Date();
    if (!includeToday) end.setUTCHours(0, 0, 0, 0);
    setRequested({ subject: { source_connection_id: selected.connection_ref.id,
      source_system: selected.provider as 'github' | 'gitlab', source_scope: selected.native_id },
      environment: selectedEnvironment.trim(), start: new Date(end.getTime() - days * 86400000).toISOString(), end: end.toISOString() });
  }
  const status = (result.error as { status?: number } | null)?.status;
  const data = !result.isFetching && !result.isError ? result.data : undefined;
  return <section className="product-lifecycle" aria-label="DORA metrics">
    <h3>DORA metrics</h3>
    <p>How often changes ship, how long they take, and how reliably they reach the selected environment.</p>
    {!!mappings.length && <label>Saved deployment <select value={mappingId} onChange={event => { setMappingId(event.target.value); setRequested(null); }}>
      <option value="">Choose manually</option>{mappings.map(item => <option key={item.id} value={item.id}>{item.name} → {profile.data?.environments.find(env => env.id === item.environment_id)?.name}</option>)}
    </select></label>}
    {mapping ? <p>Using Product profile: {mappedRepository?.label} → {mappedEnvironment?.name}{mappedEnvironment?.environment_class === 'production' ? ' (Production)' : ''}. Metrics still require verified deployment evidence.</p> : <>
    <label>Repository <select value={bindingId} onChange={event => { setBindingId(event.target.value); setRequested(null); }}>
      <option value="">Select a repository</option>{eligible.map(item => <option value={item.id} key={item.id}>
        {item.selection?.provider} · {item.selection?.namespace}/{item.selection?.native_id}
      </option>)}</select></label>
    <label>Deployment environment <input value={environment} onChange={event => { setEnvironment(event.target.value); setRequested(null); }} /></label></>}
    <label>Reporting window <select value={days} onChange={event => { setDays(Number(event.target.value)); setRequested(null); }}>
      <option value={7}>Last 7 days</option><option value={14}>Last 14 days</option><option value={30}>Last 30 days</option>
    </select></label>
    <label><input type="checkbox" checked={includeToday} onChange={event => { setIncludeToday(event.target.checked); setRequested(null); }} /> Include activity through now</label>
    <p className="product-muted">{includeToday ? 'Includes today. Values can change as more evidence arrives.' : 'Uses complete days ending at midnight UTC.'}</p>
    <button disabled={!selected || !selectedEnvironment.trim() || result.isFetching} onClick={read}>Read DORA metrics</button>
    {bindings.isSuccess && !eligible.length && <p>Connect a GitHub or GitLab repository to this project.</p>}
    {bindings.isError && <p role="alert">Repository connections are unavailable.</p>}
    {requested && result.isFetching && <p role="status">Reading deployment evidence…</p>}
    {requested && result.isError && <p role="alert">{status === 403 ? 'Repository access denied.'
      : status === 409 ? 'A complete metric snapshot is not published yet.'
        : 'DORA evidence is unavailable. Check source collection and try again.'}</p>}
    <Link to={`${workspacePath(productId, projectId, 'profile')}#product-connections`}>Review source connections</Link>
    <p><Link to={`${workspacePath(productId, projectId, 'profile')}#product-environments`}>Manage delivery settings in Product profile</Link></p>
    {data && <>
      {!data.production_qualified && <p role="status">This environment has no qualified production population. Treat these as demo or environment measurements.</p>}
      <p>Coverage: {data.coverage} · Observed deployments: {data.observed_deployments} · Successful: {data.successful_deployments}</p>
      <dl className="product-evidence-fields">{Object.entries(doraNames).map(([key, name]) => {
        const metric = data.metrics[key as keyof typeof doraNames];
        return <div key={key}><dt>{name}</dt><dd><strong>{formatDora(metric)}</strong>
          <p>Sample size: {metric.sample_size}</p>{metric.reasons.map(reason => <p key={reason}>{reasons[reason] ?? reason.replace(/_/g, ' ')}</p>)}
        </dd></div>;
      })}</dl>
      <p>Lead time samples the commit identified by each deployed revision; intervening commits are not inferred.</p>
      <p>Change failure rate uses a seven-day observation window and causal incident links. Pipeline failures alone do not count as failed production changes.</p>
      <details><summary>Evidence and freshness</summary><p>Dataset: {data.dataset_version} · Published: {data.published_at ?? 'Unknown'}</p>
        <p>Reporting window: {data.window.start} — {data.window.end}</p>
        <ul>{data.evidence.map(row => <li key={`${row.record_id}:${row.record_revision}`}>{row.record_id} · {row.record_revision}</li>)}</ul>
      </details>
    </>}
  </section>;
}
