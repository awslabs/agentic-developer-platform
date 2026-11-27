import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useAuth } from '@/hooks/useAuth';
import { getInsightEvents, getInsightSourcesStatus } from '@/services/insightsEvents';
import { listSourceBindings } from '@/services/products';

const date = (value: string | null) => value ? new Date(value).toLocaleString() : 'Not reported';
const typeLabel = (value: string) => value.replace(/_/g, ' ');

export default function ProductInsightEvents({ productId, projectId }: { productId: string; projectId: string }) {
  const { user } = useAuth();
  const [source, setSource] = useState('');
  const [eventType, setEventType] = useState('');
  const [days, setDays] = useState(30);
  const [end, setEnd] = useState(() => new Date().toISOString());
  const [cursors, setCursors] = useState<string[]>([]);
  const cursor = cursors[cursors.length - 1];
  const start = new Date(new Date(end).getTime() - days * 86400000).toISOString();
  const refresh = () => { setCursors([]); setEnd(new Date().toISOString()); };
  useEffect(() => {
    if (cursor) return;
    const timer = window.setInterval(() => setEnd(new Date().toISOString()), 30000);
    return () => window.clearInterval(timer);
  }, [cursor]);
  const bindings = useQuery({ queryKey: ['insight-event-bindings', user?.orgId, user?.id, productId, projectId],
    queryFn: () => listSourceBindings(productId, projectId), enabled: !!user, retry: false, gcTime: 0 });
  const query = useQuery({ queryKey: ['insight-events', user?.orgId, user?.id, productId, projectId, start, end, source, eventType, cursor],
    queryFn: ({ signal }) => getInsightEvents(productId, projectId, start, end, source || undefined, eventType || undefined, cursor, signal),
    enabled: !!user, retry: false, gcTime: 0 });
  const statusQuery = useQuery({ queryKey: ['insight-source-status', user?.orgId, user?.id, productId, projectId, end],
    queryFn: ({ signal }) => getInsightSourcesStatus(productId, projectId, signal), enabled: !!user, retry: false, gcTime: 0 });
  const sourceLabel = (id: string) => {
    const native: Record<string, string> = { 'adp.profile': 'ADP Product profile', 'adp.catalog': 'ADP catalog', 'adp.delivery': 'ADP agents and delivery', 'adp.usage': 'ADP usage and costs' };
    if (native[id]) return native[id];
    const selected = bindings.data?.items.find(binding => binding.selection?.connection_ref?.id === id)?.selection;
    return selected ? `${selected.provider} · ${selected.namespace}` : id;
  };
  const code = (query.error as { error?: { code?: string } } | null)?.error?.code;
  const status = (query.error as { status?: number } | null)?.status;
  return <section className="product-lifecycle" aria-label="Received Insights events">
    <h3>Events</h3>
    <section aria-label="Feed coverage">
      <h4>Feed coverage and freshness</h4>
      {statusQuery.isPending ? <p role="status">Checking feed coverage…</p> : statusQuery.isError ?
        <p role="alert">Feed coverage is unavailable. An empty Events list does not confirm collection.</p> :
        !statusQuery.data.enabled ? <p>Insights collection is disabled for this Product.</p> :
          statusQuery.data.sources.length === 0 ? <p>No feeds are configured for this Product. Configure the Insights policy in the Product profile.</p> :
            <ul>{statusQuery.data.sources.map((feed, index) => <li key={`${feed.feed}:${feed.mode}:${feed.binding_id ?? index}`}>
              <strong>{feed.feed} · {feed.mode}: {feed.state.replace(/_/g, ' ')}</strong> · {feed.connection_state}
              <p>Last attempt: {date(feed.last_attempt_at)} · Collected: {date(feed.collected_at)} · Admitted: {date(feed.admitted_at)} · Published: {date(feed.published_at)}</p>
              <p>History: {feed.history_coverage} · Published version: {feed.published_version ?? 'Not reported'} · Next retry: {date(feed.next_retry_at)}</p>
              {feed.error && <p>Error: {feed.error}</p>}<p>Action: {feed.owner_action}</p>
            </li>)}</ul>}
    </section>
    <p className="product-muted">Records received by Insights for this Product and project, across all connected sources and event types. Event time is when the source says it happened; received time is when Insights stored it. Sources without received records will not appear.</p>
    <div className="product-header-links">
      <label>Source <select value={source} onChange={event => { setSource(event.target.value); setCursors([]); }}><option value="">All sources</option>
        {Array.from(new Set([...(query.data?.sources ?? []), ...(source ? [source] : [])])).map(value => <option value={value} key={value}>{sourceLabel(value)}</option>)}</select></label>
      <label>Event type <select value={eventType} onChange={event => { setEventType(event.target.value); setCursors([]); }}><option value="">All event types</option>
        {Array.from(new Set([...(query.data?.event_types ?? []), ...(eventType ? [eventType] : [])])).map(value => <option value={value} key={value}>{typeLabel(value)}</option>)}</select></label>
      <label>Received <select value={days} onChange={event => { setDays(Number(event.target.value)); refresh(); }}>
        <option value={1}>Last 24 hours</option><option value={7}>Last 7 days</option><option value={30}>Last 30 days</option>
      </select></label>
      <button className="product-action-link" onClick={refresh} disabled={query.isFetching}>Refresh events</button>
    </div>
    {query.isPending ? <p role="status">Loading received events…</p> : query.isError ? <div role="alert">
      <p>{code === 'feature_disabled' || status === 503 ? 'The Insights event reader is currently unavailable.'
        : code === 'stale_cursor' ? 'New data arrived or access changed. Refresh events to read the current list.'
          : status === 429 ? 'This event window exceeds the read limit. Choose a shorter window.'
            : status === 403 ? 'Event access is unavailable for your current Product scope.'
              : 'Could not read the received events. Refresh to try again.'}</p>
      <button onClick={refresh}>Retry events</button>
    </div> : query.data && <>
      <p className="product-muted">Last checked: {date(query.data.generated_at)} · {cursor ? 'Viewing an earlier page' : 'Updates every 30 seconds'}</p>
      {query.data.items.length ? <div className="insights-events-scroll"><table className="insights-events-table">
        <caption className="sr-only">Events received by Insights</caption>
        <thead><tr><th scope="col">Received</th><th scope="col">Event time</th><th scope="col">Source</th><th scope="col">Event</th><th scope="col">Status</th><th scope="col">Details</th></tr></thead>
        <tbody>{query.data.items.map(row => <tr key={row.id}>
          <td>{date(row.received_at)}</td><td>{date(row.event_time)}</td><td>{sourceLabel(row.source_connection_id)}</td>
          <td>{typeLabel(row.event_type)}</td><td>{row.status ?? 'Not reported'}</td>
          <td><details><summary>{row.title}</summary><p>Record: {row.record_id}</p><p>Revision: {row.record_revision || 'Not reported'}</p>
            {row.source_scope && <p>Source scope: {row.source_scope}</p>}<p>Receipt: {row.receipt_id}</p><p>Storage status: {row.stage}</p></details></td>
        </tr>)}</tbody>
      </table></div> : <p>No received events match this selection. This does not confirm that collection is running or that every source has been collected.</p>}
      <div className="product-header-links"><button disabled={!cursors.length || query.isFetching} onClick={() => setCursors(previous => previous.slice(0, -1))}>Previous events</button>
        <button disabled={!query.data.next_cursor || query.isFetching} onClick={() => setCursors(previous => [...previous, query.data!.next_cursor!])}>Next events</button></div>
    </>}
  </section>;
}
