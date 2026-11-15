import { useEffect, useState } from 'react';
import { Alert } from '@/components/ui/Alert';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { AssetTypeIcon } from './AssetTypeIcon';
import { getProductMap, type ProductMap } from '@/services/knowledge';

export function ProductExplore({ productId }: { productId: string }) {
  const [map, setMap] = useState<ProductMap | null>(null);
  const [selection, setSelection] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setMap(null);
    setSelection(null);
    setLoading(true);
    setError(false);
    void getProductMap(productId, controller.signal)
      .then(result => { if (!controller.signal.aborted) setMap(result); })
      .catch(() => { if (!controller.signal.aborted) setError(true); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [productId, revision]);

  const activeMap = map?.product_id === productId ? map : null;
  const selected = activeMap?.components.find(component => component.id === selection);
  return <section aria-label="Explore Product architecture" className="mb-6">
    <Card>
      <div className="flex items-center justify-between gap-3">
        <div><h3 className="text-lg font-semibold">Explore Product architecture</h3>
          <p className="text-sm">Current, source-backed components and supported calls; unknown relationships are not shown as facts.</p></div>
        <Button type="button" variant="secondary" size="sm" onClick={() => setRevision(value => value + 1)}>Refresh map</Button>
      </div>
      {loading && <p aria-live="polite">Loading architecture…</p>}
      {error && <Alert variant="warning" title="Architecture unavailable">The map could not be checked. Retry; this is not an empty architecture.</Alert>}
      {activeMap && <>
        {activeMap.coverage.status !== 'complete' && <Alert variant="warning" title="Incomplete architecture coverage">
          {activeMap.coverage.omissions.map(omission => omission.replace(/_/g, ' ')).join(', ') || 'Some sources are unavailable'}.
          {activeMap.coverage.truncated ? ' Map truncated; ' : ' '}Showing available components only.
        </Alert>}
        <p className="text-sm">Analyzed revisions: {activeMap.coverage.analyzed_revisions.join(', ') || 'none verified'}; sources: {activeMap.coverage.source_count}; limit: {activeMap.coverage.max_nodes} components.</p>
        {activeMap.groups.length === 0 && <p aria-live="polite">No current architecture has been verified for this Product.</p>}
        <div className="grid gap-4 md:grid-cols-2">
          <div aria-label="Architecture components">
            {activeMap.groups.map(group => <div key={group.id} className="mt-4">
              <h4 className="flex items-center gap-2 font-semibold"><AssetTypeIcon type="repo" /> {group.name}</h4>
              <p className="text-sm">Source {group.source_id}; revision {group.analyzed_revision}</p>
              <ul>{activeMap.components.filter(component => component.group_id === group.id).map(component =>
                <li key={component.id}><Button type="button" variant="ghost" onClick={() => setSelection(component.id)}
                  aria-pressed={selection === component.id}>{component.name} <Badge variant="info">{component.type}</Badge></Button></li>)}</ul>
            </div>)}
          </div>
          <div aria-live="polite">
            {selected ? <article aria-label="Component evidence">
              <h4 className="font-semibold">{selected.name}</h4>
              <p>{selected.responsibility}</p>
              <p className="text-sm">{selected.file}{selected.line ? `:${selected.line}` : ''} · Source {selected.source_id} · analyzed revision {selected.analyzed_revision} · {selected.origin}</p>
              <h5 className="font-semibold">Source evidence</h5>
              <ol>{selected.evidence_refs.map((ref, index) => <li key={`${ref.version_id}:${ref.start}:${index}`}>
                {ref.object_key}: version {ref.version_id}, bytes {ref.start}–{ref.end}
              </li>)}</ol>
              <h5 className="font-semibold">Supported calls</h5>
              <ul>{activeMap.edges.filter(edge => edge.from_id === selected.id).map(edge => {
                const related = activeMap.components.find(component => component.id === edge.to_id);
                return related && <li key={edge.id}><Button type="button" variant="ghost" onClick={() => setSelection(related.id)}>
                  Follow call to {related.name}</Button></li>;
              })}</ul>
              {!activeMap.edges.some(edge => edge.from_id === selected.id) && <p>No supported trace is available for this component.</p>}
            </article> : <p>Select a component to inspect its responsibility, evidence and supported calls.</p>}
          </div>
        </div>
      </>}
    </Card>
  </section>;
}
