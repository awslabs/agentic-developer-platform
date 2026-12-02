import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useAuth } from '@/hooks/useAuth';
import { getInsightEvents, refreshInsightDataset } from '@/services/insightsEvents';
import type { StoryTrace } from '@/services/engineeringInsights';
import ProductStoryTrace from './ProductStoryTrace';

export default function ProductDeliveries({ productId, projectId }: { productId: string; projectId: string }) {
  const { user } = useAuth();
  const [end, setEnd] = useState(() => new Date().toISOString());
  const [cursor, setCursor] = useState<string>();
  const [story, setStory] = useState<StoryTrace['subject_ref']>();
  const start = new Date(Date.parse(end) - 29 * 86400000).toISOString();
  const refresh = useQuery({ queryKey: ['delivery-refresh', user?.orgId, user?.id, productId, projectId, end],
    queryFn: () => refreshInsightDataset(productId, projectId), enabled: !!user, retry: false,
    refetchOnWindowFocus: false, staleTime: Infinity, gcTime: 0 });
  const query = useQuery({ queryKey: ['delivery-issues', user?.orgId, user?.id, productId, projectId, start, end, cursor],
    queryFn: ({ signal }) => getInsightEvents(productId, projectId, start, end, undefined, 'story_issue', cursor, signal),
    enabled: !!user && !refresh.isPending, retry: false, gcTime: 0 });
  const seen = new Set<string>();
  const issues = (query.data?.items ?? []).filter(row => {
    if (!row.story_ref) return false;
    const key = JSON.stringify(row.story_ref);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  return <section className="product-lifecycle" aria-label="Project deliveries">
    <h3>Deliveries</h3><p>Choose an issue to follow its agent work, pull or merge request, tests and deployment.</p>
    <p className="product-muted">Issues with evidence received in the last 29 days. Missing evidence is shown explicitly.</p>
    {refresh.isPending && <p role="status">Updating delivery history from collected events…</p>}
    {refresh.isError && <p role="status">History could not be updated. Showing available evidence; try Refresh deliveries again shortly.</p>}
    {!refresh.isPending && query.isPending && <p role="status">Loading recent issues…</p>}
    {query.isError && <p role="alert">Recent issues are unavailable. Check source collection in Events, or look up an issue below.</p>}
    {query.isSuccess && !issues.length && <p>No linked issues are available on this page. Collection may still be pending. You can look up an issue below.</p>}
    <ul className="delivery-issue-list">{issues.map(row => <li key={row.id}><button onClick={() => setStory(row.story_ref)}>
      <strong>{row.title}</strong><br />{row.source_system === 'github' ? 'GitHub' : 'GitLab'} · #{row.story_ref!.native_number} · {row.status ?? 'Status not reported'}<span className="delivery-open">View delivery →</span>
    </button></li>)}</ul>
    <div className="product-header-links"><button disabled={query.isFetching || refresh.isFetching} onClick={() => { setCursor(undefined); setEnd(new Date().toISOString()); }}>Refresh deliveries</button>
      <button disabled={query.isFetching || !query.data?.next_cursor} onClick={() => setCursor(query.data?.next_cursor ?? undefined)}>More issues</button></div>
    {!refresh.isPending && <ProductStoryTrace key={`${JSON.stringify(story) ?? 'lookup'}:${end}`} productId={productId} projectId={projectId} initialStory={story} />}
  </section>;
}
