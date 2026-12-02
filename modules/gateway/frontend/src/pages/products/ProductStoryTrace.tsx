import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { useAuth } from '@/hooks/useAuth';
import { getStoryEvidence, getStoryTrace } from '@/services/engineeringInsights';
import type { StoryTrace as StoryTraceResponse } from '@/services/engineeringInsights';
import { getProduct, listSourceBindings, verifySourceBinding } from '@/services/products';
import { workspacePath } from './productWorkspaceNavigation';
import DeliveryTimeline from './DeliveryTimeline';

type Props = { productId: string; projectId: string; initialStory?: StoryTraceResponse['subject_ref'] };

export default function StoryTrace({ productId, projectId, initialStory }: Props) {
  const { user } = useAuth();
  const [bindingId, setBindingId] = useState<string | null>(null);
  const [nativeId, setNativeId] = useState(initialStory?.native_number ?? '');
  const [end, setEnd] = useState(() => new Date().toISOString());
  const [cursor, setCursor] = useState<string | undefined>();
  const [requested, setRequested] = useState(false);
  const [readVersion, setReadVersion] = useState(0);
  const [evidenceError, setEvidenceError] = useState('');
  const [checkingSource, setCheckingSource] = useState(false);
  const [sourceError, setSourceError] = useState('');
  const timeline = useRef<HTMLDivElement>(null);
  const start = new Date(new Date(end).getTime() - 29 * 86400000).toISOString();
  const bindings = useQuery({ queryKey: ['story-bindings', user?.orgId, user?.id, productId, projectId],
    queryFn: () => listSourceBindings(productId, projectId), enabled: !!user, retry: false, gcTime: 0 });
  const eligible = bindings.data?.items.filter(item => ['healthy', 'degraded', 'unverified'].includes(item.status) && item.selection?.kind === 'repository' &&
    ['github', 'gitlab'].includes(item.selection.provider) && /^[1-9][0-9]*$/.test(item.selection.native_id) &&
    item.selection.connection_ref?.id) ?? [];
  const selected = eligible.find(item => bindingId !== null ? item.id === bindingId : initialStory && item.selection?.connection_ref?.id === initialStory.source_connection_id && item.selection?.provider === initialStory.source_system && item.selection?.native_id === initialStory.source_scope);
  const autoRead = useRef(false);
  const source: StoryTraceResponse['subject_ref'] | null = selected?.selection?.connection_ref?.id && selected.selection
    ? { source_connection_id: selected.selection.connection_ref.id,
        source_system: selected.selection.provider as 'github' | 'gitlab', source_scope: selected.selection.native_id, native_number: nativeId } : null;
  const query = useQuery({ queryKey: ['story-trace', user?.orgId, user?.id, productId, projectId, source, start, end, cursor, readVersion],
    queryFn: ({ signal }) => getStoryTrace(productId, projectId, source!, start, end, cursor, signal),
    enabled: requested && !!user && !!source && /^[1-9][0-9]*$/.test(nativeId), retry: false, gcTime: 0 });
  const status = (query.error as { status?: number } | null)?.status;
  const errorCode = (query.error as { error?: { code?: string } } | null)?.error?.code;
  useEffect(() => {
    if (initialStory && requested && query.data && !query.isFetching && !query.isError) {
      timeline.current?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
    }
  }, [initialStory, requested, query.data, query.isFetching, query.isError]);
  const readStory = useCallback(async () => {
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
  }, [selected, checkingSource, productId, projectId, bindings]);
  useEffect(() => {
    if (initialStory && selected && !autoRead.current) {
      autoRead.current = true;
      void readStory();
    }
  }, [initialStory, selected, readStory]);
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
  return <section className="product-lifecycle" aria-label="Story trace"><details open={!initialStory}><summary>Find an issue or change the reporting window</summary><p>Select a connected repository and issue number to follow its delivery.</p>
    <label>Repository <select disabled={checkingSource} value={selected?.id ?? ''} onChange={event => { setBindingId(event.target.value); setRequested(false); setCursor(undefined); }}><option value="">Select a repository</option>
      {eligible.map(item => <option key={item.id} value={item.id}>{item.selection?.provider} · {item.selection?.display_name || `${item.selection?.namespace}/${item.selection?.native_id}`}{item.status === 'healthy' ? '' : ' · Recheck needed'}</option>)}</select></label>
    <label>Issue number <input disabled={checkingSource} value={nativeId} onChange={event => { setNativeId(event.target.value); setRequested(false); setCursor(undefined); }} /></label>
    <label>Through (UTC) <input disabled={checkingSource} aria-label="Story window end" type="datetime-local" value={end.slice(0, 16)} onChange={event => { if (!event.target.value) return; setEnd(new Date(event.target.value + 'Z').toISOString()); setRequested(false); setCursor(undefined); }} /></label>
    <button disabled={checkingSource || !source || !/^[1-9][0-9]*$/.test(nativeId)} onClick={() => void readStory()}>Show delivery</button>
    </details>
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
    {query.data && requested && !query.isError && !query.isFetching && <><div ref={timeline}><DeliveryTimeline trace={query.data} /></div><details><summary>Technical evidence and downloads</summary><p>Dataset {query.data.dataset_version} · {query.data.gaps.length ? 'Partial evidence' : 'Published evidence'}</p>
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
      </details><button disabled={!query.data.next_cursor} onClick={() => setCursor(query.data?.next_cursor ?? undefined)}>Next story events</button>
    </>}
  </section>;
}

