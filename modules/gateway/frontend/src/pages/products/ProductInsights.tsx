import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useAuth } from '@/hooks/useAuth';
import { Modal } from '@/components/ui';
import { deploymentSetting } from '@/config/runtime';
import { createPipelineGrant, createPipelineJob, getBusinessContextEvidence, getPipelineHistory, getPipelineJob, getStoryEvidence, getStoryTrace, isPipelinePublished, pipelineGrantRequest, pipelineJobRequest, preparePipelineSources } from '@/services/engineeringInsights';
import type { PipelineGrantRequest, PipelineHistory as PipelineHistoryResponse, PipelineJob, PipelineJobRequest, StoryTrace as StoryTraceResponse } from '@/services/engineeringInsights';
import { getProduct, listSourceBindings, verifySourceBinding } from '@/services/products';
import { workspacePath } from './productWorkspaceNavigation';
import ProductInsightEvents from './ProductInsightEvents';
import ProductDora from './ProductDora';

const reports = {
  delivery: { title: 'Delivery performance', source: 'DevLake', description: 'PR cycle time, throughput and production delivery metrics.', metrics: [
    ['PR cycle time', 'Median time from PR creation to merge. Requires collected PR timestamps and declared source coverage. This does not measure time to production.'],
    ['Merged PR throughput', 'Distinct PRs merged in a reporting period. Requires a complete, deduplicated source population.'],
    ['Deployment frequency', 'Eligible successful production deployments per reporting period. Requires a production environment mapping and deployment feed.'],
    ['Change failure rate', 'Failed production deployments divided by eligible deployments. Requires causal incident links and a completed 7-day observation window.'],
  ] },
  quality: { title: 'Quality & acceptance', source: 'Engineering Insights', description: 'Requirements coverage, test execution and acceptance evidence.', metrics: [
    ['Acceptance criteria with passing evidence', 'Applicable criteria with passing test evidence at the required revision. Requires versioned criteria, test mappings and execution results.'],
    ['Acceptance evidence gaps', 'Missing test mappings, missing execution evidence and failing results. Unverified criteria remain visible and do not count as passed.'],
    ['Flaky tests', 'Inconsistent outcomes across repeated executions of the same test identity and revision. Requires retained retries and repeated attempts.'],
  ] },
  outcomes: { title: 'Engineering outcomes', source: 'Engineering Insights', description: 'Delivery, production quality, rework, cost and human effort.', metrics: [
    ['Lead time per story', 'Earliest linked commit to the first successful production deployment completing the accepted story. Requires story, commit and deployment lineage.'],
    ['Stories shipped per team per week', 'Distinct stories first completed in production per reporting week. Requires dated team ownership and accepted completion.'],
    ['Change failure rate', 'Failed eligible production deployments divided by eligible deployments, after the full 7-day observation window. Requires causal failure links.'],
    ['Rework rate', 'Shipped stories requiring a corrective fix or revert within 30 days, divided by eligible shipped stories with a complete observation window.'],
    ['Total cost per story', 'All in-scope team delivery costs, including labor and unfinished work, divided by stories first shipped. Requires reconciled costs and approved allocations.'],
    ['Human effort per shipped story', 'Calibrated active team delivery hours divided by stories first shipped. Unattended agent runtime is excluded. Requires effort evidence and explicit coverage.'],
  ] },
};
type Report = keyof typeof reports;
type Props = { productId: string; projectId: string };

function StoryTrace({ productId, projectId }: Props) {
  const { user } = useAuth();
  const [bindingId, setBindingId] = useState('');
  const [nativeId, setNativeId] = useState('');
  const [end, setEnd] = useState(() => new Date().toISOString());
  const [cursor, setCursor] = useState<string | undefined>();
  const [requested, setRequested] = useState(false);
  const [readVersion, setReadVersion] = useState(0);
  const [evidenceError, setEvidenceError] = useState('');
  const [checkingSource, setCheckingSource] = useState(false);
  const [sourceError, setSourceError] = useState('');
  const start = new Date(new Date(end).getTime() - 29 * 86400000).toISOString();
  const bindings = useQuery({ queryKey: ['story-bindings', user?.orgId, user?.id, productId, projectId],
    queryFn: () => listSourceBindings(productId, projectId), enabled: !!user, retry: false, gcTime: 0 });
  const eligible = bindings.data?.items.filter(item => ['healthy', 'degraded', 'unverified'].includes(item.status) && item.selection?.kind === 'repository' &&
    ['github', 'gitlab'].includes(item.selection.provider) && /^[1-9][0-9]*$/.test(item.selection.native_id) &&
    item.selection.connection_ref?.id) ?? [];
  const selected = eligible.find(item => item.id === bindingId);
  const source: StoryTraceResponse['subject_ref'] | null = selected?.selection?.connection_ref?.id && selected.selection
    ? { source_connection_id: selected.selection.connection_ref.id,
        source_system: selected.selection.provider as 'github' | 'gitlab', source_scope: selected.selection.native_id, native_number: nativeId } : null;
  const query = useQuery({ queryKey: ['story-trace', user?.orgId, user?.id, productId, projectId, source, start, end, cursor, readVersion],
    queryFn: ({ signal }) => getStoryTrace(productId, projectId, source!, start, end, cursor, signal),
    enabled: requested && !!user && !!source && /^[1-9][0-9]*$/.test(nativeId), retry: false, gcTime: 0 });
  const status = (query.error as { status?: number } | null)?.status;
  const errorCode = (query.error as { error?: { code?: string } } | null)?.error?.code;
  async function readStory() {
    if (!selected || checkingSource) return;
    setSourceError('');
    setCheckingSource(true);
    setRequested(false);
    try {
      // Recheck on each explicit read: a tab may have outlived the source's
      // verification window. This does not grant collection or start a job.
      const profile = await getProduct(productId, projectId);
      const verified = await verifySourceBinding(productId, projectId, selected.id, profile.revision);
      const current = await bindings.refetch();
      if (verified.status !== 'succeeded' || current.data?.items.find(item => item.id === selected.id)?.status !== 'healthy') throw new Error('verification_incomplete');
      setCursor(undefined);
      setReadVersion(value => value + 1);
      setRequested(true);
    } catch {
      setSourceError('Could not verify repository access. Review the Product connection and try again.');
    } finally { setCheckingSource(false); }
  }
  async function downloadEvidence(node: StoryTraceResponse['nodes'][number]) {
    if (!source) return;
    setEvidenceError('');
    try {
      const blob = await getStoryEvidence(productId, projectId, source, start, end, cursor, node);
      const url = URL.createObjectURL(blob);
      try {
        const link = document.createElement('a');
        link.href = url;
        link.download = node.report?.artifact_id ?? 'report';
        link.click();
      } finally { URL.revokeObjectURL(url); }
    } catch (error) {
      if ((error as { status?: number }).status === 403) setRequested(false);
      setEvidenceError((error as { status?: number }).status === 403 ? 'Report access denied.' : 'Report unavailable or verification failed.');
    }
  }
  return <section className="product-lifecycle" aria-label="Story trace"><h3>Story trace</h3>
    <label>Repository <select disabled={checkingSource} value={bindingId} onChange={event => { setBindingId(event.target.value); setRequested(false); setCursor(undefined); }}><option value="">Select a repository</option>
      {eligible.map(item => <option key={item.id} value={item.id}>{item.selection?.provider} · {item.selection?.namespace}/{item.selection?.native_id}{item.status === 'healthy' ? '' : ' · Recheck needed'}</option>)}</select></label>
    <label>Story number <input disabled={checkingSource} value={nativeId} onChange={event => { setNativeId(event.target.value); setRequested(false); setCursor(undefined); }} /></label>
    <label>Window end <input disabled={checkingSource} aria-label="Story window end" type="datetime-local" value={end.slice(0, 16)} onChange={event => { setEnd(new Date(event.target.value).toISOString()); setRequested(false); setCursor(undefined); }} /></label>
    <button disabled={checkingSource || !source || !/^[1-9][0-9]*$/.test(nativeId)} onClick={() => void readStory()}>Read story trace</button>
    {bindings.isPending && <p role="status">Loading repositories…</p>}
    {bindings.isSuccess && !eligible.length && <p>No accessible GitHub or GitLab repositories are connected to this Product project. <Link to={`${workspacePath(productId, projectId, 'profile')}#product-connections`}>Review Product connections</Link></p>}
    {checkingSource && <p role="status">Checking repository access…</p>}
    {sourceError && <p role="alert">{sourceError} <Link to={`${workspacePath(productId, projectId, 'profile')}#product-connections`}>Review Product connections</Link></p>}
    {bindings.isError && <p role="alert">Story sources are unavailable for this scope.</p>}
    {requested && query.isPending && <p role="status">Loading story evidence…</p>}
    {requested && query.isError && <p role="alert">{status === 403 ? 'Story access denied.'
      : status === 409 ? errorCode === 'stale_cursor' ? 'Story cursor stale. Read the story again.' : 'Story snapshot pending.'
        : status === 429 ? 'Story trace exceeds the read limit.' : 'Story trace unavailable.'}</p>}
    {evidenceError && <p role="alert">{evidenceError}</p>}
    {query.data && requested && !query.isError && !query.isFetching && <><p>Dataset {query.data.dataset_version} · {query.data.gaps.length ? 'Partial evidence' : 'Published evidence'}</p>
      <p>Source observed: {query.data.freshness.source_observed_at ?? 'Unknown'} · Aggregated: {query.data.freshness.aggregated_at ?? 'Unknown'} · Published: {query.data.freshness.published_at ?? 'Unknown'}</p>
      {Object.entries(query.data.accounting_by_currency_and_basis).map(([currency, bases]) =>
        Object.entries(bases).map(([basis, value]) => <p key={`${currency}:${basis}`}>
          {currency} · {basis}: {value.known_subtotal} known{value.complete ? '' : ' · Total unknown (partial evidence)'}
        </p>))}
      {query.data.nodes.length ? <ul>{query.data.nodes.map((node, index) => <li key={`${node.record_id}:${node.record_revision}:${index}`}>
        <details><summary>{node.record_type} · {node.record_id} · {node.event_time}</summary>
          <p>State: {node.state ?? 'Unknown'} · Current-scope backfill: {node.historical_membership ?? 'Historical Product membership unknown'}</p>
          <p>Revision: {node.record_revision} · Head SHA: {node.head_sha || 'Unknown'} · Reviewed SHA: {node.reviewed_sha || 'Unknown'} · Merge SHA: {node.merge_sha || 'Unknown'}</p>
          {node.record_type === 'native_run_report' && <p>Developer/reviewer attempt {node.payload?.attempt ?? 'Unknown'} · Outcome: {node.payload?.terminal_receipt?.outcome ?? 'Unknown'}</p>}
          {node.record_type === 'native_action' && node.payload?.action_kind === 'deployment_verification' && <p>Deployment observation: {node.payload.detail?.deployment_receipt?.operation_key ?? 'Unknown'}</p>}
          {node.record_type === 'test_result' && <p>Test attempt {node.attempt ?? 'Unknown'} · Outcome: {node.outcome ?? 'Unknown'}</p>}
          {node.report && <p>Admitted report: {node.report.artifact_id} · SHA-256 {node.report.sha256}</p>}
          {node.report && node.evidence_token && <button onClick={() => void downloadEvidence(node)}>Download admitted report</button>}
          {node.coverage && <p>Code coverage: {node.coverage.covered}/{node.coverage.total}</p>}
          {node.record_type === 'deployment_attempt' && <p>Deployment attempt: {node.deployment_id} · Outcome: {node.outcome ?? 'Unknown'} · Receipt SHA-256: {node.receipt_sha256 ?? 'Unknown'}</p>}
          {node.gaps?.length ? <p>Missing: {node.gaps.join(', ')}</p> : null}</details></li>)}</ul> : <p>{query.data.gaps.length
        ? 'No admitted story records in this window; evidence is incomplete.' : 'No admitted story records in this window.'}</p>}
      {query.data.gaps.length > 0 && <p>Missing: {query.data.gaps.join(', ')}</p>}
      <button disabled={!query.data.next_cursor} onClick={() => setCursor(query.data?.next_cursor ?? undefined)}>Next story events</button>
    </>}
  </section>;
}

function BusinessEvidence({ productId, projectId }: Props) {
  const { user } = useAuth();
  const [asOf, setAsOf] = useState(() => new Date().toISOString());
  const [cursors, setCursors] = useState<string[]>([]);
  const cursor = cursors[cursors.length - 1];
  const query = useQuery({ queryKey: ['engineering-insights', user?.orgId, user?.id, productId, projectId, asOf, cursor],
    queryFn: ({ signal }) => getBusinessContextEvidence(productId, projectId, asOf, cursor, signal), retry: false,
    staleTime: 0, gcTime: 0 });
  const status = (query.error as { status?: number } | null)?.status;
  return <section className="product-lifecycle"><h3>Business-context evidence</h3>
    <p className="product-muted">Published work and cost associations for this product and project. These records do not establish the outcome metrics above.</p>
    {query.isPending ? <p role="status">Loading published evidence…</p> : query.isError ? <div role="alert"><p>{status === 404 || status === 403
      ? 'Published evidence is unavailable for this scope or your current access. Ask the product owner to check publication and source access.'
      : status === 409 ? 'The evidence snapshot or its authorization is incomplete. Ask the Insights owner to reconcile and republish it, then retry.'
        : status === 501 ? 'This evidence view is not enabled in this deployment. Ask the platform owner to enable Engineering Insights results.'
          : 'Could not load a valid evidence snapshot. Retry; if this persists, ask the Insights owner to check the results service.'}</p><button className="product-action-link" onClick={() => void query.refetch()}>Retry evidence</button></div>
      : query.data && <>
        <dl className="product-evidence-fields"><div><dt>Snapshot requested</dt><dd>{new Date(query.data.as_of).toLocaleString()}</dd></div><div><dt>Dataset</dt><dd>{query.data.dataset_version}</dd></div><div><dt>Coverage</dt><dd>Complete for this published view</dd></div><div><dt>Mapped work items</dt><dd>{query.data.work_count}</dd></div>
          <div><dt>Recorded costs</dt><dd>{Object.entries(query.data.cost_by_currency).map(([currency, value]) => `${value} ${currency}`).join(' · ') || 'No cost evidence in this snapshot'}</dd></div></dl>
        <details><summary>Source records &amp; mapping versions</summary><p>{query.data.mapping_versions.join(', ')}</p><ul>{query.data.contexts.map((context, index) => <li key={index}>{context.subject_ref.record_type} · {context.subject_ref.record_id} · revision {context.subject_ref.record_revision}</li>)}</ul></details>
        <div className="product-header-links"><button disabled={!cursors.length || query.isFetching} onClick={() => setCursors(items => items.slice(0, -1))}>Previous records</button><button disabled={!query.data.next_cursor || query.isFetching} onClick={() => setCursors(items => [...items, query.data!.next_cursor!])}>Next records</button></div>
      </>}
    <button className="product-action-link" onClick={() => { setCursors([]); setAsOf(new Date().toISOString()); }}>Check latest publication</button>
  </section>;
}

function Sources({ productId, projectId }: Props) {
  const { user } = useAuth();
  const query = useQuery({ queryKey: ['insight-source-bindings', user?.orgId, user?.id, productId, projectId], queryFn: () => listSourceBindings(productId, projectId), retry: false, gcTime: 0 });
  return <div className="product-lifecycle"><p>Connections come from Product profile. Selecting a connection does not authorize historical collection or confirm metric coverage.</p>
    {query.isPending ? <p role="status">Loading saved sources…</p> : query.isError ? <p role="alert">Could not load saved sources. <button onClick={() => void query.refetch()}>Retry sources</button></p>
      : <ul>{query.data?.items.length ? query.data.items.map(binding => <li className="product-activity-row" key={binding.id}><div><h3>{binding.selection?.provider ?? 'Saved source'} · {binding.selection?.kind ?? 'Source'}</h3><p>{binding.selection?.namespace} {binding.selection?.native_id}</p><p className="product-muted">Binding status: {binding.status}. Analytics collection not reported by this view.</p></div></li>) : <li>No source bindings are saved for this project.</li>}</ul>}
    <Link className="product-action-link" to={`${workspacePath(productId, projectId, 'profile')}#product-connections`}>Review product connections</Link></div>;
}

function PipelineHistory({ productId, projectId }: Props) {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const requestController = useRef<AbortController | null>(null);
  const [selection, setSelection] = useState<string[] | null>(null);
  const [days, setDays] = useState(7);
  const [end, setEnd] = useState(() => new Date().toISOString());
  const [cursors, setCursors] = useState<string[]>([]);
  const [accessDenied, setAccessDenied] = useState(false);
  const start = new Date(new Date(end).getTime() - days * 86400000 + (days === 30 ? 60000 : 0)).toISOString();
  const cursor = cursors[cursors.length - 1];
  const bindings = useQuery({ queryKey: ['pipeline-bindings', user?.orgId, user?.id, productId, projectId],
    queryFn: () => listSourceBindings(productId, projectId), enabled: !!user && !accessDenied, retry: false, gcTime: 0 });
  const eligible = useMemo(() => bindings.data?.items.filter(binding => binding.status !== 'revoked' &&
    (binding.selection?.provider === 'gitlab' || binding.selection?.provider === 'jenkins' || binding.selection?.provider === 'github')) ?? [], [bindings.data?.items]);
  const selectedIds = useMemo(() => {
    const automatic = eligible.length === 1 || eligible.length === 2 && eligible[0].selection?.provider !== eligible[1].selection?.provider
      ? eligible.map(binding => binding.id) : [];
    return (selection ?? automatic).slice().sort();
  }, [selection, eligible]);
  const selectionKey = selectedIds.join(':');
  const preparation = useQuery({ queryKey: ['pipeline-preparation', user?.orgId, user?.id, productId, projectId, selectionKey],
    queryFn: ({ signal }) => preparePipelineSources(productId, projectId, selectedIds, signal),
    enabled: selectedIds.length > 0 && !!user && !accessDenied, retry: false, gcTime: 0 });
  const prepared = preparation.data;
  const needsConsent = prepared?.sources.filter(source => source.consent.state === 'absent' || source.consent.state === 'expired') ?? [];
  const consentEligible = !!prepared?.cell && prepared.refresh.state === 'consent_required' && needsConsent.length > 0 &&
    prepared.sources.every(source => source.status === 'healthy' && ['usable', 'absent', 'expired'].includes(source.consent.state));
  const refreshEligible = !!prepared?.cell && prepared.refresh.state === 'ready' && prepared.sources.every(source =>
    source.status === 'healthy' && source.consent.state === 'usable' && !!source.consent.grant_id && !!source.consent.expires_at);
  const blocked = prepared?.refresh.state === 'blocked' || prepared?.refresh.state === 'consent_required' && !consentEligible ||
    prepared?.refresh.state === 'ready' && !refreshEligible;
  const [confirmConsent, setConfirmConsent] = useState(false);
  const [pendingRequest, setPendingRequest] = useState<{ kind: 'grant'; request: PipelineGrantRequest } | { kind: 'job'; request: PipelineJobRequest; startedAt: number } | null>(null);
  const [job, setJob] = useState<PipelineJob | null>(null);
  const [startedAt, setStartedAt] = useState(0);
  const [grantDeadline, setGrantDeadline] = useState(0);
  const [publicationStartedAt, setPublicationStartedAt] = useState(0);
  const [stage, setStage] = useState<'idle' | 'admitting' | 'polling' | 'publication' | 'check_again' | 'published' | 'failed'>('idle');
  const [checking, setChecking] = useState(false);
  const [actionError, setActionError] = useState('');
  const scope = [user?.orgId, user?.id, productId, projectId];
  const query = useQuery({ queryKey: ['pipeline-history', ...scope, selectionKey, start, end, cursor],
    queryFn: ({ signal }) => getPipelineHistory(productId, projectId, start, end, cursor, signal, selectedIds),
    enabled: selectedIds.length > 0 && !!user && !accessDenied, retry: false, gcTime: 0 });
  const status = (query.error as { status?: number } | null)?.status;
  const unavailable = (value: string | number | null) => value === null || value === '' ? 'Unavailable' : String(value);
  const date = (value: string | null) => value ? new Date(value).toLocaleString() : 'Unavailable';
  const nativeLink = (url: string | null) => {
    try { return url && /^https?:$/.test(new URL(url).protocol) ? url : null; } catch { return null; }
  };
  useEffect(() => () => {
    requestController.current?.abort();
    for (const name of ['pipeline-history', 'pipeline-preparation', 'pipeline-bindings']) {
      const queryKey = [name, user?.orgId, user?.id, productId, projectId];
      void queryClient.cancelQueries({ queryKey });
      queryClient.removeQueries({ queryKey });
    }
  }, [queryClient, user?.orgId, user?.id, productId, projectId]);
  const resetAction = useCallback(() => {
    requestController.current?.abort();
    setPendingRequest(null); setJob(null); setStage('idle'); setChecking(false); setActionError(''); setConfirmConsent(false); setCursors([]);
  }, []);
  const denyScope = useCallback(() => {
    resetAction(); setAccessDenied(true);
    for (const name of ['pipeline-history', 'pipeline-preparation', 'pipeline-bindings']) {
      const queryKey = [name, user?.orgId, user?.id, productId, projectId];
      void queryClient.cancelQueries({ queryKey });
      queryClient.removeQueries({ queryKey });
    }
  }, [resetAction, queryClient, user?.orgId, user?.id, productId, projectId]);
  useEffect(() => {
    if (!accessDenied && [query.error, preparation.error, bindings.error].some(error => {
      const status = (error as { status?: number } | null)?.status;
      return status === 403 || status === 404;
    })) denyScope();
  }, [accessDenied, query.error, preparation.error, bindings.error, denyScope]);
  const mutationError = (error: unknown) => {
    const failure = error as { status?: number; detail?: { code?: string } };
    return failure.status === 404 || failure.status === 403 ? 'Collection is unavailable for your current access.'
      : failure.status === 409 ? `Collection request conflicted (${failure.detail?.code ?? 'stale selection'}). Check the selected sources before starting a new request.`
        : failure.detail?.code ? `Collection request could not be confirmed (${failure.detail.code}). Retry this request or check the selected sources.`
          : 'Collection request could not be confirmed. Retry the same request; do not start another collection.';
  };
  const submitGrant = async (request: PipelineGrantRequest) => {
    setPendingRequest({ kind: 'grant', request }); setStage('admitting'); setActionError('');
    const controller = new AbortController(); requestController.current = controller;
    try {
      await createPipelineGrant(productId, projectId, request, controller.signal);
      if (!controller.signal.aborted) {
        setPendingRequest(null); setConfirmConsent(false);
        await preparation.refetch();
        if (!controller.signal.aborted) setStage('idle');
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        const failure = error as { status?: number; detail?: { code?: string } };
        if (failure.status === 403 || failure.status === 404) { denyScope(); return; }
        if (failure.status === 409 && failure.detail?.code === 'stale_source_or_profile') {
          setPendingRequest(null); void preparation.refetch();
        }
        setStage('idle'); setActionError(mutationError(error));
      }
    }
  };
  const submitJob = async (request: PipelineJobRequest, admittedAt: number) => {
    setPendingRequest({ kind: 'job', request, startedAt: admittedAt }); setStage('admitting'); setActionError('');
    const controller = new AbortController(); requestController.current = controller;
    try {
      const admitted = await createPipelineJob(productId, projectId, request, controller.signal);
      if (!controller.signal.aborted) {
        setPendingRequest(null); setStartedAt(admittedAt);
        setJob({ job_id: admitted.job_id, tenant_id: admitted.tenant_id, state: admitted.state, product_id: productId,
          project_id: projectId, cell_id: preparation.data!.cell!.id, created_at: new Date(admittedAt).toISOString(), receipt: null });
        setStage('polling');
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        const failure = error as { status?: number; detail?: { code?: string } };
        if (failure.status === 403 || failure.status === 404) { denyScope(); return; }
        if (failure.status === 409 && failure.detail?.code === 'stale_source_or_profile') {
          setPendingRequest(null); void preparation.refetch();
        }
        setStage('idle'); setActionError(mutationError(error));
      }
    }
  };
  const authorize = () => {
    if (prepared && consentEligible) void submitGrant(pipelineGrantRequest(prepared, needsConsent[0]));
  };
  const refresh = () => {
    if (!prepared || !refreshEligible) return;
    const now = Date.now();
    const deadline = Math.min(...prepared.sources.map(source => new Date(source.consent.expires_at!).getTime()));
    if (now >= deadline || now - new Date(start).getTime() > 30 * 86400000) {
      setActionError('Consent or the selected window expired. Check the selected sources and window again.');
      void preparation.refetch(); return;
    }
    setGrantDeadline(deadline);
    void submitJob(pipelineJobRequest(prepared, start), now);
  };
  const completePublication = useCallback((published: PipelineHistoryResponse) => {
    void queryClient.cancelQueries({ queryKey: ['pipeline-history', user?.orgId, user?.id, productId, projectId] });
    queryClient.setQueryData(['pipeline-history', user?.orgId, user?.id, productId, projectId, selectionKey, start, end, undefined], published);
    setCursors([]); setStage('published');
  }, [queryClient, user?.orgId, user?.id, productId, projectId, selectionKey, start, end]);
  useEffect(() => {
    if (!job || (stage !== 'polling' && stage !== 'publication')) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const deadline = stage === 'polling' ? Math.min(startedAt + 30 * 60000, grantDeadline) : publicationStartedAt + 2 * 60000;
    const expire = () => {
      controller.abort(); clearTimeout(timer); setStage('check_again');
    };
    const deadlineTimer = setTimeout(expire, Math.max(0, deadline - Date.now()));
    const check = async () => {
      if (controller.signal.aborted) return;
      if (Date.now() >= deadline) { expire(); return; }
      try {
        if (stage === 'polling') {
          const observed = await getPipelineJob(productId, projectId, job.job_id, controller.signal);
          if (controller.signal.aborted) return;
          if (observed.state === 'succeeded') {
            if (!observed.receipt?.content_digest || observed.selected_sources?.length !== selectedIds.length ||
              !observed.selected_sources.every(source => selectedIds.includes(source.binding_id))) {
              setActionError('Collection succeeded but its source and receipt details are unavailable. Check the compatible service revision.');
              setStage('failed'); return;
            }
            setJob(observed); setPublicationStartedAt(Date.now()); setStage('publication'); return;
          }
          if (observed.state !== 'pending' && observed.state !== 'running') {
            setActionError(`Collection ended with state ${observed.state}. Check sources before requesting another refresh.`);
            setStage('failed'); return;
          }
        } else {
          const published = await getPipelineHistory(productId, projectId, start, end, undefined, controller.signal, selectedIds);
          if (controller.signal.aborted) return;
          if (isPipelinePublished(published, job)) {
            completePublication(published); return;
          }
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        const failure = error as { status?: number };
        if (failure.status === 403 || failure.status === 404) {
          denyScope(); return;
        }
      }
      timer = setTimeout(() => void check(), 5000);
    };
    void check();
    return () => { controller.abort(); clearTimeout(timer); clearTimeout(deadlineTimer); };
  }, [stage, job, startedAt, grantDeadline, publicationStartedAt, productId, projectId, selectedIds, start, end, completePublication, denyScope]);
  const checkAgain = async () => {
    if (!job || checking) return;
    setChecking(true);
    setActionError('');
    const controller = new AbortController(); requestController.current = controller;
    try {
      let observed = job;
      if (job.state !== 'succeeded') observed = await getPipelineJob(productId, projectId, job.job_id, controller.signal);
      if (controller.signal.aborted) return;
      if (observed.state === 'pending' || observed.state === 'running') {
        setActionError('Collection is still pending. Check again later; no additional job was submitted.'); return;
      }
      if (observed.state !== 'succeeded' || !observed.receipt?.content_digest || observed.selected_sources?.length !== selectedIds.length ||
        !observed.selected_sources.every(source => selectedIds.includes(source.binding_id))) {
        setActionError('Collection did not return a compatible successful source receipt.'); setStage('failed'); return;
      }
      setJob(observed);
      const published = await getPipelineHistory(productId, projectId, start, end, undefined, controller.signal, selectedIds);
      if (controller.signal.aborted) return;
      if (isPipelinePublished(published, observed)) {
        completePublication(published);
      } else setActionError('Matching publication is still pending. Check again later.');
    } catch (error) {
      if (!controller.signal.aborted) {
        const status = (error as { status?: number }).status;
        if (status === 403 || status === 404) denyScope();
        else setActionError(mutationError(error));
      }
    }
    finally { if (!controller.signal.aborted) setChecking(false); }
  };
  if (accessDenied) return <section className="product-lifecycle" aria-label="Pipeline history"><h3>Pipeline history</h3>
    <p role="alert">Pipeline history and collection are unavailable for this scope or current access.</p>
    <button onClick={() => setAccessDenied(false)}>Retry pipeline access</button>
  </section>;
  return <section className="product-lifecycle" aria-label="Pipeline history">
    <h3>Pipeline history</h3>
    <label>History window <select value={days} onChange={event => { resetAction(); setDays(Number(event.target.value)); }}>
      <option value={1}>Past day</option><option value={7}>Past 7 days</option><option value={30}>Past 30 days</option>
    </select></label>
    <p className="product-muted">UTC window: {start} to {end}. Pipeline history is source evidence, not a delivery metric.</p>
    <div className="product-header-links">{eligible.map(binding => <label key={binding.id}>
      <input type="checkbox" aria-label={`${binding.selection?.provider} source ${binding.selection?.namespace}/${binding.selection?.native_id}`}
        checked={selectedIds.includes(binding.id)} disabled={!selectedIds.includes(binding.id) && selectedIds.length >= 20}
        onChange={event => { resetAction(); setSelection((event.target.checked
          ? [...selectedIds, binding.id] : selectedIds.filter(id => id !== binding.id)).sort()); }} />
      {binding.selection?.provider} · {binding.selection?.namespace}/{binding.selection?.native_id}
    </label>)}</div>
    {bindings.isError && <p role="alert">Could not load Product source bindings. <button onClick={() => void bindings.refetch()}>Retry sources</button></p>}
    {!selectedIds.length ? <p>Select one or more saved GitLab, Jenkins or GitHub sources to prepare refresh.</p>
      : preparation.isPending ? <p role="status">Checking source readiness…</p> : preparation.isError ? <p role="alert">Could not prepare these sources. <button onClick={() => void preparation.refetch()}>Retry preparation</button></p>
        : <div><p>Refresh readiness: {preparation.data.refresh.state}{preparation.data.refresh.reason ? ` (${preparation.data.refresh.reason})` : ''}.</p>
          {preparation.data.sources.map(source => <p key={source.binding_id}>{source.label} · {source.provider} · consent {source.consent.state}</p>)}
          {consentEligible && <><p>Collection consent is missing or expired for {needsConsent.map(source => source.label).join(', ')}. Confirm before granting collection access; collection starts only when you choose Refresh.</p>
            {confirmConsent
              ? <button disabled={stage === 'admitting' || preparation.isFetching || !!pendingRequest} onClick={authorize}>Confirm collection consent</button>
              : <button disabled={stage === 'admitting' || preparation.isFetching || !!pendingRequest} onClick={() => setConfirmConsent(true)}>Authorize collection for selected sources</button>}</>}
          {refreshEligible && <button disabled={stage === 'admitting' || stage === 'polling' || stage === 'publication' || stage === 'check_again' || preparation.isFetching || !!pendingRequest} onClick={refresh}>Refresh pipelines</button>}
          {blocked && <div><p role="status">{preparation.data.refresh.reason === 'disabled' ? 'Pipeline refresh is disabled in this deployment. Ask the platform owner to enable it.'
              : preparation.data.refresh.reason === 'runtime_unavailable' ? 'No eligible collection runtime is available for this Project. Review its setup.'
                : preparation.data.refresh.reason === 'consent_revoked' ? 'Collection consent was revoked. Review consent in Product source setup; it will not renew automatically.'
                  : 'Selected sources or consent are stale or unavailable. Recheck this selection before granting or collecting.'}</p>
              {preparation.data.refresh.reason !== 'disabled' && <><button onClick={() => { resetAction(); void preparation.refetch(); }}>Recheck selected sources</button>{' '}
                <Link to={`${workspacePath(productId, projectId, 'profile')}#product-connections`}>Review Product source setup</Link></>}</div>}
        </div>}
    {pendingRequest && stage !== 'admitting' && <button onClick={() => void (pendingRequest.kind === 'grant'
      ? submitGrant(pendingRequest.request) : submitJob(pendingRequest.request, pendingRequest.startedAt))}>Retry the same {pendingRequest.kind} request</button>}
    {actionError && <p role="alert">{actionError}</p>}
    {stage === 'admitting' && <p role="status">Confirming collection request…</p>}
    {stage === 'polling' && <p role="status">Collecting selected sources…</p>}
    {stage === 'publication' && <p role="status">Collection succeeded; waiting for matching source and receipt publication…</p>}
    {stage === 'check_again' && <p role="status">Collection or publication is still unconfirmed. Check again later; this does not submit another job.</p>}
    {stage === 'check_again' && <button disabled={checking} onClick={() => void checkAgain()}>Check existing job again</button>}
    {stage === 'published' && <p role="status">Matching pipeline publication is available.</p>}
    {!selectedIds.length ? null : query.isPending ? <p role="status">Loading pipeline history…</p> : query.isError ? <div role="alert"><p>{status === 404 || status === 403
      ? 'Pipeline history is unavailable for this scope or current access.'
      : status === 409 ? 'The pipeline snapshot changed or is incomplete. Check again after publication.'
        : status === 503 ? 'Pipeline history is not available right now.' : 'Could not load pipeline history.'}</p>
      <button className="product-action-link" onClick={() => void query.refetch()}>Retry history</button></div>
      : query.data && <>
        <p>Coverage: {query.data.coverage.status}{query.data.coverage.reasons.length ? ` (${query.data.coverage.reasons.join(', ')})` : ''} · Last published: {date(query.data.as_of)}</p>
        {query.data.coverage.refresh?.state === 'failed' && <p role="alert">Latest refresh failed: {unavailable(query.data.coverage.refresh.reason)}. Previously published records remain available.</p>}
        {query.data.coverage.refresh?.state === 'pending' && <p role="status">Latest refresh is awaiting publication.</p>}
        {query.data.items.length ? <ul>{query.data.items.map((row, index) => <li className="product-activity-row" key={`${row.provider}:${row.source_ref.source_connection_id}:${row.native_id}:${index}`}>
          <div><h4>{row.provider} · {unavailable(row.source_name)}</h4><p>{nativeLink(row.url)
            ? <a href={nativeLink(row.url)!} target="_blank" rel="noopener noreferrer">Open source pipeline</a>
            : 'Source link unavailable'} · {row.native_id}</p>
            <p>Started: {date(row.started_at)} · Finished: {date(row.finished_at)} · Duration: {row.duration_seconds === null ? 'Unavailable' : `${row.duration_seconds} seconds`}</p>
            <p>Status: {unavailable(row.status)} · Result: {unavailable(row.result)} · Original status: {unavailable(row.original_status)} · Original result: {unavailable(row.original_result)}</p>
            {row.provider === 'github' && <p>GitHub run {row.source_ref.run_id} · Attempt {row.source_ref.run_attempt}</p>}
          </div></li>)}</ul> : query.data.coverage.status === 'complete' ? <p>No pipeline records in this window. Coverage: complete.</p>
            : <p>Pipeline records are unavailable for this window while coverage is {query.data.coverage.status}.</p>}
        <div className="product-header-links"><button disabled={!cursors.length || query.isFetching} onClick={() => setCursors(items => items.slice(0, -1))}>Previous pipelines</button><button disabled={!query.data.next_cursor || query.isFetching} onClick={() => setCursors(items => [...items, query.data!.next_cursor!])}>Next pipelines</button></div>
      </>}
    <button className="product-action-link" disabled={!!pendingRequest || stage === 'admitting' || stage === 'polling' || stage === 'publication' || stage === 'check_again'} onClick={() => { resetAction(); setEnd(new Date().toISOString()); void preparation.refetch(); }}>Check latest pipelines</button>
  </section>;
}

export default function ProductInsights(props: Props) {
  const { user } = useAuth();
  const [tab, setTab] = useState<'overview' | 'events'>('overview');
  const [report, setReport] = useState<Report | null>(null);
  const [metric, setMetric] = useState<number | null>(null);
  const [sources, setSources] = useState(false);
  const [evidence, setEvidence] = useState(false);
  const [history, setHistory] = useState(false);
  const [story, setStory] = useState(false);
  const [dora, setDora] = useState(false);
  const selected = report ? reports[report] : null;
  return <section className="blueprint-card product-card product-lifecycle" aria-label="Product insights">
    <header className="product-section-heading"><div><h2>Insights</h2><p className="product-muted">Understand delivery performance, quality and engineering outcomes.</p></div><button className="product-action-link" onClick={() => setSources(true)}>Data sources &amp; coverage</button></header>
    <button className="product-action-link" onClick={() => setDora(value => !value)} aria-expanded={dora}>DORA metrics</button>
    {dora && <ProductDora key={`${props.productId}:${props.projectId}`} {...props} />}
    <nav className="product-build-tabs" role="tablist" aria-label="Insights views" onKeyDown={event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === 'Home' ? 'overview' : event.key === 'End' ? 'events' : tab === 'overview' ? 'events' : 'overview';
      setTab(next);
      (event.currentTarget.querySelectorAll('button')[next === 'events' ? 1 : 0] as HTMLButtonElement).focus();
    }}>
      {(['overview', 'events'] as const).map(value => <button key={value} id={`insights-${value}-tab`} role="tab" aria-selected={tab === value} aria-controls="insights-view-panel" tabIndex={tab === value ? 0 : -1} onClick={() => setTab(value)}>{value === 'events' ? 'Events' : 'Overview'}</button>)}
    </nav>
    <div role="tabpanel" id="insights-view-panel" aria-labelledby={`insights-${tab}-tab`}>
    {tab === 'events' ? <ProductInsightEvents key={`${user?.orgId}:${user?.id}:${props.productId}:${props.projectId}`} {...props} /> : <>
    <p className="product-muted">Team-level reporting · Current product and project</p>
    <button className="product-action-link" onClick={() => setHistory(value => !value)} aria-expanded={history}>Pipeline history</button>
    {history && <PipelineHistory key={`${user?.orgId}:${user?.id}:${props.productId}:${props.projectId}`} {...props} />}
    {deploymentSetting('VITE_INSIGHTS_STORY_TRACE_ENABLED') === 'true' && <><button className="product-action-link" onClick={() => setStory(value => !value)} aria-expanded={story}>Story trace</button>
      {story && <StoryTrace key={`${user?.orgId}:${user?.id}:${props.productId}:${props.projectId}`} {...props} />}</>}
    <ul>{Object.entries(reports).map(([id, entry]) => <li className="product-activity-row" key={id}><div><h3>{entry.title}</h3><p className="product-muted">{entry.description}</p><p className="product-muted">{entry.source} · Metrics not available in this UI yet</p></div><button className="product-action-link" onClick={() => { setReport(id as Report); setMetric(null); setEvidence(false); }}>View report</button></li>)}</ul>
    <details><summary>Where these insights come from</summary><p>DevLake collects engineering-tool data. Engineering Insights links requirements, tests, runs and delivery evidence. Metrics need qualified source events, definitions and coverage before values can be shown.</p></details>
    </>}</div>
    <Modal isOpen={sources} onClose={() => setSources(false)} title="Data sources & coverage" size="xl">{sources && <div className="product-workspace"><Sources {...props} /></div>}</Modal>
    <Modal isOpen={!!selected} onClose={() => { setReport(null); setMetric(null); setEvidence(false); }} title={selected ? metric === null ? selected.title : selected.metrics[metric][0] : ''} size="xl">
      {selected && <div className="product-workspace product-lifecycle"><p className="product-muted">{selected.source} · Current product and project</p>
        {metric === null ? <><p>Metrics are not available in this UI yet. Review the definitions and required evidence below.</p><ul>{selected.metrics.map(([name], index) => <li className="product-activity-row" key={name}><div><h3>{name}</h3><span className="product-availability">Awaiting metric integration</span></div><button className="product-action-link" onClick={() => setMetric(index)}>Definition &amp; evidence</button></li>)}</ul>
          {report === 'outcomes' && <><button className="product-action-link" onClick={() => setEvidence(value => !value)} aria-expanded={evidence}>Inspect published business-context evidence</button>{evidence && <BusinessEvidence {...props} />}</>}
        </> : <><p>{selected.metrics[metric][1]}</p><dl className="product-evidence-fields"><div><dt>Provenance</dt><dd>{selected.source}</dd></div><div><dt>Freshness &amp; coverage</dt><dd>No qualified metric dataset is exposed by this UI yet.</dd></div><div><dt>Next step</dt><dd>Review connected sources with the Insights owner and enable the metric’s collection and reporting integration.</dd></div></dl><button className="product-action-link" onClick={() => setMetric(null)}>← Back to report</button></>}
      </div>}
    </Modal>
  </section>;
}
