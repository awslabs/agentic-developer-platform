import { useEffect, useState, type ReactNode } from 'react';
import { Alert } from '@/components/ui/Alert';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { sourceLabel } from './sourceLabel';
import { IndexedAt } from './IndexedAt';
import { ProductComponentTrace } from './ProductComponentTrace';
import { AssetTypeIcon } from './AssetTypeIcon';
import { getProductMap, type ProductMap } from '@/services/knowledge';

export function ProductExplore({ productId, emptyState, refreshKey = 0, onRefresh }: {
  productId: string; emptyState?: ReactNode; refreshKey?: number; onRefresh?: () => void;
}) {
  const [map, setMap] = useState<ProductMap | null>(null);
  const [repository, setRepository] = useState('');
  const [selection, setSelection] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setMap(null);
    setRepository('');
    setSelection(null);
    setLoading(true);
    setError(false);
    void getProductMap(productId, controller.signal)
      .then(result => { if (!controller.signal.aborted) setMap(result); })
      .catch(() => { if (!controller.signal.aborted) setError(true); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [productId, revision, refreshKey]);

  const activeMap = map?.product_id === productId ? map : null;
  const selected = activeMap?.components.find(component => component.id === selection && (!repository || component.group_id === repository));
  const groups = activeMap?.groups.filter(group => !repository || group.id === repository) ?? [];
  return <section aria-label="Explore Product architecture" className="mb-6">
    <Card>
      <div className="flex items-center justify-between gap-3">
        <div><h2 className="text-lg font-semibold">Architecture</h2>
          <p className="text-sm">Components and relationships across this Product’s repositories. Select a component to inspect its source and calls.</p></div>
        <Button type="button" variant="secondary" size="sm" onClick={() => onRefresh ? onRefresh() : setRevision(value => value + 1)}>Refresh map</Button>
      </div>
      {loading && <p aria-live="polite">Loading architecture…</p>}
      {error && <Alert variant="warning" title="Architecture unavailable">The map could not be checked. Retry; this is not an empty architecture.</Alert>}
      {activeMap && <>
        {activeMap.components.length > 0 && activeMap.coverage.status !== 'complete' && <Alert variant="warning" title="Incomplete architecture coverage">
          {activeMap.coverage.omissions.map(omission => omission.replace(/_/g, ' ')).join(', ') || 'Some sources are unavailable'}.
          {activeMap.coverage.truncated ? ' Map truncated; ' : ' '}Showing available components only.
        </Alert>}
        {activeMap.components.length > 0 && <details className="mt-2 text-sm"><summary className="cursor-pointer">Index details</summary><p>Analyzed revisions: {activeMap.coverage.analyzed_revisions.join(', ') || 'none verified'}; sources: {activeMap.coverage.source_count}; limit: {activeMap.coverage.max_nodes} components.</p></details>}
        {activeMap.components.length === 0 && <div aria-live="polite" className="min-w-0 break-words"><p>No current architecture has been verified for this Product.</p>{emptyState}</div>}
        {activeMap.groups.length > 0 && <label className="mt-4 block text-sm font-medium">Repository
          <select className="ml-3 rounded border border-gray-300 bg-white px-3 py-2 dark:border-gray-600 dark:bg-gray-800" value={repository}
            onChange={event => { setRepository(event.target.value); setSelection(null); }}>
            <option value="">All repositories</option>
            {activeMap.groups.map(group => <option key={group.id} value={group.id}>{sourceLabel(group.name)}</option>)}
          </select>
        </label>}
        <div className="grid min-w-0 gap-4 md:grid-cols-2">
          <div aria-label="Architecture components">
            {groups.map(group => <div key={group.id} className="mt-4">
              <h4 className="flex items-center gap-2 font-semibold"><AssetTypeIcon type="repo" /> {sourceLabel(group.name)}</h4>
              <details className="text-sm"><summary className="cursor-pointer">Indexed revision</summary><p className="break-all">{group.analyzed_revision}</p></details>
              <p className="text-sm"><IndexedAt value={group.indexed_at} /></p>
              <ul>{activeMap.components.filter(component => component.group_id === group.id).map(component =>
                <li key={component.id}><Button type="button" variant="ghost" onClick={() => setSelection(component.id)}
                  className="max-w-full break-all text-left" aria-pressed={selection === component.id}>{component.name} <Badge variant="info">{component.type}</Badge></Button></li>)}</ul>
            </div>)}
          </div>
          <div aria-live="polite" className="min-w-0 break-words">
            {selected ? <article aria-label="Component evidence">
              <h4 className="font-semibold">{selected.name}</h4>
              <p>{selected.responsibility}</p>
              <p className="text-sm break-all">{selected.file}{selected.line ? `:${selected.line}` : ''}</p>
              <details className="mt-3 text-sm"><summary className="cursor-pointer">Source details</summary>
              <p className="break-all">{selected.file}{selected.line ? `:${selected.line}` : ''} · Source {selected.source_id} · analyzed revision {selected.analyzed_revision} · {selected.origin}</p>
              <h5 className="font-semibold">Source evidence</h5>
              <ol>{selected.evidence_refs.map((ref, index) => <li key={`${ref.version_id}:${ref.start}:${index}`}>
                {ref.object_key}: version {ref.version_id}, bytes {ref.start}–{ref.end}
              </li>)}</ol>
              </details>
              <h5 className="mt-3 font-semibold">Calls from this component</h5>
              <ul>{activeMap.edges.filter(edge => edge.from_id === selected.id).map(edge => {
                const related = activeMap.components.find(component => component.id === edge.to_id);
                return related && <li key={edge.id}><Button type="button" variant="ghost" onClick={() => setSelection(related.id)}>
                  Follow call to {related.name}</Button></li>;
              })}</ul>
              {!activeMap.edges.some(edge => edge.from_id === selected.id) && <p>No outgoing calls are shown in this map.</p>}
              <ProductComponentTrace key={selected.id} productId={productId} target={selected.record_id} sourceId={selected.source_id} revision={selected.analyzed_revision} />
            </article> : activeMap.components.length > 0 && <p>Select a component to inspect its responsibility, evidence and supported calls.</p>}
          </div>
        </div>
      </>}
    </Card>
  </section>;
}
