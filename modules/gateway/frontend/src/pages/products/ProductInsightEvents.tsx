import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useAuth } from '@/hooks/useAuth';
import { getInsightEvents, getInsightSourcesStatus } from '@/services/insightsEvents';
import { listSourceBindings } from '@/services/products';
import { EventIcon, eventTypeLabel, eventTitle, eventStatus, providerLabel, sourceLink, repositoryLabel } from './insightEventPresentation';

const date = (value: string | null) => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString() : 'Not reported';


export default function ProductInsightEvents({ productId, projectId, showCollectionDetails = false }: { productId: string; projectId: string; showCollectionDetails?: boolean }) {
  const { user } = useAuth();
  const [source, setSource] = useState('');
  const [eventType, setEventType] = useState('');
  const diagnostics = eventType === 'delivery_coverage';
  const itemLabel = diagnostics ? 'checkpoints' : 'activities';
  const changeView = (type: string) => { setEventType(type); setCursors([]); };
  const [days, setDays] = useState(30);
  const [end, setEnd] = useState(() => new Date().toISOString());
  const [cursors, setCursors] = useState<string[]>([]);
  const cursor = cursors[cursors.length - 1];
  const start = new Date(new Date(end).getTime() - days * 86400000).toISOString();
  const refresh = () => { setCursors([]); setEnd(new Date().toISOString()); };
  const bindings = useQuery({ queryKey: ['insight-event-bindings', user?.orgId, user?.id, productId, projectId],
    queryFn: () => listSourceBindings(productId, projectId), enabled: !!user, retry: false, gcTime: 0 });
  const eventKey = ['insight-events', user?.orgId, user?.id, productId, projectId, start, end, source, eventType, cursor];
  const query = useQuery({ queryKey: eventKey,
    queryFn: ({ signal }) => getInsightEvents(productId, projectId, start, end, source || undefined, eventType || undefined, cursor, signal),
    enabled: !!user, retry: false, gcTime: 0,
    placeholderData: (data, previous) => [1, 2, 3, 4, 7, 8, 9].every(index => previous?.queryKey[index] === eventKey[index])
      && Date.parse(String(previous?.queryKey[6])) - Date.parse(String(previous?.queryKey[5])) === days * 86400000 ? data : undefined });
  const [autoRefresh, setAutoRefresh] = useState(true);
  useEffect(() => {
    if (!autoRefresh || cursor || query.isFetching) return;
    const timer = window.setTimeout(() => setEnd(new Date().toISOString()), 30000);
    return () => window.clearTimeout(timer);
  }, [autoRefresh, cursor, query.isFetching, end]);
  const statusQuery = useQuery({ queryKey: ['insight-source-status', user?.orgId, user?.id, productId, projectId, end],
    queryFn: ({ signal }) => getInsightSourcesStatus(productId, projectId, signal), enabled: !!user, retry: false, gcTime: 0 });
  const sourceLabel = (id: string, scope?: string | null, url?: string) => {
    const native: Record<string, string> = { 'adp.profile': 'ADP Product profile', 'adp.catalog': 'ADP catalog', 'adp.delivery': 'ADP agents and delivery', 'adp.usage': 'ADP usage and costs' };
    if (native[id]) return native[id];
    const matches = bindings.data?.items.filter(binding => binding.selection?.connection_ref?.id === id) ?? [];
    const selected = (scope ? matches.find(binding => binding.selection?.native_id === scope) : matches.length === 1 ? matches[0] : undefined)?.selection;
    const provider = selected?.provider ?? query.data?.items.find(row => row.source_connection_id === id)?.source_system
      ?? statusQuery.data?.sources.find(feed => feed.source_connection_id === id)?.feed;
    const name = repositoryLabel(selected?.display_name || selected?.namespace, url, provider);
    return provider ? `${providerLabel(provider)}${name ? ` · ${name}` : ''}` : 'Connected source';
  };
  const knownSources = Array.from(new Set([...(query.data?.sources ?? []), ...(bindings.data?.items.flatMap(binding =>
    binding.selection?.kind === 'repository' && binding.selection.connection_ref?.id ? [binding.selection.connection_ref.id] : []) ?? []), ...(statusQuery.data?.sources.flatMap(feed => feed.source_connection_id ? [feed.source_connection_id] : []) ?? []), ...(source ? [source] : [])]));
  const code = (query.error as { error?: { code?: string } } | null)?.error?.code;
  const status = (query.error as { status?: number } | null)?.status;
  return <section className="product-lifecycle insights-events" aria-label="Received Insights events">
    <h3>{diagnostics ? 'Collection diagnostics' : 'Activity stream'}</h3>
    {diagnostics ? <div>
      <p className="product-muted">Collection checkpoints record which time windows have been checked. They help distinguish no activity from missing data and support DORA calculations. They are excluded from the activity timeline.</p>
      <button className="product-action-link" onClick={() => changeView('')}>Back to activity</button>
    </div> : <p className="product-muted">Follow issues, agent work, CI and deployments across this project. Newest activity appears first. New events appear after collection; this page checks for updates automatically.</p>}
    <div className="insights-collection-summary">
      {statusQuery.isPending ? <span role="status">Checking collection…</span> : statusQuery.isError ?
        <span role="alert">Collection status is unavailable. Received events may still be available below.</span> :
        !statusQuery.data.enabled ? <span>Collection is disabled for this Product.</span> :
        !statusQuery.data.sources.length ? <span>No feeds configured. Connect a source in the Product profile.</span> :
        <span>{statusQuery.data.sources.length} collection feeds · {statusQuery.data.sources.filter(feed => ['delayed', 'authorization_required', 'unavailable'].includes(feed.state)).length} need attention</span>}
    </div>
    <div className="insights-filter-panel"><div className="insights-filter-grid insights-event-filters">
      <label>Source <select value={source} onChange={event => { setSource(event.target.value); setCursors([]); }}><option value="">All sources</option>
        {knownSources.map(value => <option value={value} key={value}>{sourceLabel(value)}</option>)}</select></label>
      {!diagnostics && <label>Event type <select value={eventType} onChange={event => { setEventType(event.target.value); setCursors([]); }}><option value="">All event types</option>
        {Array.from(new Set([...(query.data?.event_types ?? []).filter(type => type !== 'delivery_coverage'), ...(eventType ? [eventType] : [])])).map(value => <option value={value} key={value}>{eventTypeLabel(value)}</option>)}</select></label>}
      <label>Collected <select value={days} onChange={event => { setDays(Number(event.target.value)); refresh(); }}>
        <option value={1}>Last 24 hours</option><option value={7}>Last 7 days</option><option value={30}>Last 30 days</option>
      </select></label>
      </div><div className="insights-toolbar">
        <button className="product-action-link" onClick={refresh} disabled={query.isFetching}>Refresh events</button>
        <button className="product-action-link" onClick={() => { setSource(''); setEventType(''); refresh(); }} disabled={!source && !eventType}>Clear filters</button>
        <div className="insights-window-option"><label><input type="checkbox" checked={autoRefresh} onChange={event => setAutoRefresh(event.target.checked)} /> Auto-refresh activity</label></div>
      </div>
    </div>
    {query.isPending ? <p role="status">Loading received events…</p> : query.isError ? <div role="alert">
      <p>{code === 'feature_disabled' || status === 503 ? 'Events are temporarily unavailable. Your collected evidence is retained; try refreshing.'
        : code === 'stale_cursor' ? 'New data arrived or access changed. Refresh events to read the current list.'
          : status === 429 ? 'This event window exceeds the read limit. Choose a shorter window.'
            : status === 403 ? 'Event access is unavailable for your current Product scope.'
              : 'Could not read the received events. Refresh to try again.'}</p>
      <button onClick={refresh}>Retry events</button>
    </div> : query.data && <>
      <p className="product-muted">Last checked: {date(query.data.generated_at)} · {cursor ? 'Viewing an earlier page' : query.isFetching ? 'Checking for new activity…' : autoRefresh ? 'Checks for updates every 30 seconds' : 'Automatic updates paused'}</p>
      <div className="product-list-pagination" aria-label="Event pagination">
        <span>{query.data.total_items !== undefined ? `Showing ${query.data.items.length ? (query.data.page_offset ?? 0) + 1 : 0}–${(query.data.page_offset ?? 0) + query.data.items.length} of ${query.data.total_items} ${itemLabel}` : `Showing ${query.data.items.length} ${itemLabel}`}{query.data.next_cursor ? ' · More available' : ''}</span>
      <button className="product-action-link" disabled={!cursors.length || query.isFetching} onClick={() => setCursors(previous => previous.slice(0, -1))}>Previous events</button>
        <button className="product-action-link" disabled={!query.data.next_cursor || query.isFetching} onClick={() => setCursors(previous => [...previous, query.data!.next_cursor!])}>Next events</button>
      </div>
      {!diagnostics && <p className="product-muted">Deployments are grouped into one activity. Expand a deployment to follow its status changes and evidence.</p>}
      {!!query.data.grouped_records && <p className="product-muted">{query.data.grouped_records} related records grouped. Original S3 evidence is retained.</p>}
      {query.data.items.length ? <div className="insights-events-scroll"><table className="insights-events-table">
        <caption className="sr-only">{diagnostics ? 'Collection checkpoints' : 'Events received by Insights'}</caption>
        <thead><tr><th scope="col">{diagnostics ? 'Checkpoint' : 'Activity'}</th><th scope="col">Result</th><th scope="col">Source</th><th scope="col">When</th></tr></thead>
        <tbody>{query.data.items.map(row => {
          const result = eventStatus(row.status);
          const link = sourceLink(row.url);
          return <tr key={row.id}>
            <td><div className="insights-event-heading"><EventIcon type={row.event_type} /><div>
              <span className="insights-event-kind">{eventTypeLabel(row.event_type)}</span>
              <strong>{eventTitle(row)}</strong>
              {(row.environment || row.source_commit) && <p className="product-muted">{row.environment}{row.environment && row.source_commit ? ' · ' : ''}{row.source_commit && <span title={row.source_commit}>Commit {row.source_commit.slice(0, 8)}</span>}</p>}
              {link && <a className="insights-event-link" href={link} target="_blank" rel="noopener noreferrer">Open in {providerLabel(row.source_system)} ↗</a>}
              {row.history ? <details className="insights-event-evidence"><summary>Deployment history · {row.history_count} {row.history_count === 1 ? 'update' : 'updates'}</summary>
                {row.history_count! > row.history.length && <p>Showing the latest {row.history.length} of {row.history_count} updates in this window.</p>}
                <ol>{row.history.map(observation => {
                  const outcome = eventStatus(observation.status);
                  return <li key={observation.id}>
                    <span className={`insights-event-status ${outcome.tone}`}><span aria-hidden="true">{outcome.mark}</span> {outcome.label}</span>
                    {' · '}<time dateTime={observation.observed_at ?? observation.event_time ?? observation.received_at}>{date(observation.observed_at ?? observation.event_time ?? observation.received_at)}</time>
                    {!observation.observed_at && !observation.event_time && ' (collection time)'}
                    {observation.native_job_id && <span> · Job #{observation.native_job_id}</span>}
                    {observation.native_status_id && <span> · Status #{observation.native_status_id}</span>}
                    <details><summary>Evidence details</summary>
                      <p>Record: {observation.record_id}</p><p>Revision: {observation.record_revision || 'Not reported'}</p>
                      {observation.source_commit && <p>Commit: {observation.source_commit}</p>}
                      <p>Collected: {date(observation.received_at)}</p><p>Receipt: {observation.receipt_id}</p><p>Storage status: {observation.stage}</p>
                    </details>
                  </li>;
                })}</ol>
              </details> : <details className="insights-event-evidence"><summary>Evidence details</summary>
                <p>Record: {row.record_id}</p><p>Revision: {row.record_revision || 'Not reported'}</p>
                <p>Collected: {date(row.received_at)}</p><p>Receipt: {row.receipt_id}</p><p>Storage status: {row.stage}</p>
              </details>}
            </div></div></td>
            <td data-label="Result"><span className={`insights-event-status ${result.tone}`} title={row.status ?? 'Event received; no outcome reported'}><span aria-hidden="true">{result.mark}</span> {result.label}</span></td>
            <td data-label="Source">{sourceLabel(row.source_connection_id, row.source_scope, row.url)}</td>
            <td data-label="When"><time dateTime={row.event_time ?? row.received_at}>{date(row.event_time ?? row.received_at)}</time><small className="insights-event-kind">{row.event_time ? 'Source event time' : 'Collection time; event time unavailable'}</small></td>
          </tr>;
        })}</tbody>
      </table></div> : <p className="insights-empty-state">{diagnostics ? 'No collection checkpoints match this selection.' : 'No received events match this selection.'} Try another source or time window. Check collection details below if expected activity is missing.</p>}

    </>}
    <details className="insights-feed-details" id="insights-collection-details" open={showCollectionDetails}>
      <summary>Collection details</summary>
      <section aria-label="Feed coverage">
        {!diagnostics && <p><button className="product-action-link" onClick={() => changeView('delivery_coverage')}>View collection checkpoints</button> · Diagnostic records are kept separate from project activity.</p>}
        <p className="product-muted">The list is ordered by source event time, using collection time when the source does not report a time. The Collected filter controls when Insights received the records. A successful collection does not guarantee every type of evidence is available.</p>
        {statusQuery.data?.sources.map((feed, index) => <div className="insights-feed-row" key={`${feed.feed}:${feed.mode}:${feed.binding_id ?? index}`}>
          <strong>{providerLabel(feed.feed)} · {feed.mode.includes('pipeline') ? 'CI pipelines' : feed.mode.includes('deployment') ? 'Deployments' : feed.mode.includes('story') ? 'Issues and pull requests' : 'Activity'}: {feed.state.replace(/_/g, ' ')}</strong>
          <p>Last collected: {date(feed.collected_at)} · Next retry: {date(feed.next_retry_at)}</p>
          <p>Action: {feed.owner_action}</p>
          <details><summary>Technical details</summary>
            <p>Feed: {feed.mode} · Connection: {feed.connection_state} · History: {feed.history_coverage}</p>
            <p>Admitted: {date(feed.admitted_at)} · Published: {date(feed.published_at)}</p>
            <p>Version: {feed.published_version ?? 'Not reported'}</p>{feed.error && <p>Error: {feed.error}</p>}
          </details>
        </div>)}
      </section>
    </details>
  </section>;
}
