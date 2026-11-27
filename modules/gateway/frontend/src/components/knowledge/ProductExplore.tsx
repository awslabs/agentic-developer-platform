import { useEffect, useState, type ReactNode } from 'react';
import { Alert } from '@/components/ui/Alert';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { sourceLabel } from './sourceLabel';
import { IndexedAt } from './IndexedAt';
import { ProductComponentTrace } from './ProductComponentTrace';
import { AssetTypeIcon } from './AssetTypeIcon';
import { ArchitectureDiagram } from './ArchitectureDiagram';
import { ArchitectureInventory } from './ArchitectureInventory';
import { getProductMap, saveArchitectureView, type ProductMap } from '@/services/knowledge';

function sourceFileUrl(repository: string | undefined, file: string, revision: string, line?: number) {
  if (!repository) return null;
  try {
    const url = new URL(repository);
    if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash) return null;
    const segments = url.pathname.split('/').filter(Boolean);
    const github = url.hostname === 'github.com' && segments.length === 2;
    const gitlab = (url.hostname === 'gitlab.com' && segments.length >= 2)
      || (url.origin === window.location.origin && segments[0] === 'gitlab' && segments.length >= 3);
    if (!github && !gitlab) return null;
    return `${url.origin}${url.pathname.replace(/\/$/, '').replace(/\.git$/, '')}/${gitlab ? '-/' : ''}blob/${encodeURIComponent(revision)}/${file.split('/').map(encodeURIComponent).join('/')}${line ? `#L${line}` : ''}`;
  } catch { return null; }
}

export function ProductExplore({ productId, emptyState, refreshKey = 0, onRefresh, sourceIds, onSaved }: {
  productId: string; emptyState?: ReactNode; refreshKey?: number; onRefresh?: () => void; sourceIds?: string[]; onSaved?: () => void;
}) {
  const [map, setMap] = useState<ProductMap | null>(null);
  const [location, setLocation] = useState<{ path: string; sourceId?: string }>({ path: '' });
  const [mode, setMode] = useState<'overview' | 'calls'>('overview');
  const [repository, setRepository] = useState('');
  const [selection, setSelection] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [revision, setRevision] = useState(0);
  const [saveName, setSaveName] = useState('');
  const [saving, setSaving] = useState(false);
  const [saveStatus, setSaveStatus] = useState('');
  const [saveRequest, setSaveRequest] = useState<{ key: string; id: string } | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setMap(null);
    setRepository('');
    setSelection(null);
    setSaveStatus('');
    setSaveName('');
    setSaveRequest(null);
    setLoading(true);
    setError(false);
    void getProductMap(productId, controller.signal, { overview: mode === 'overview', directory: location.path, source_id: location.sourceId })
      .then(result => { if (!controller.signal.aborted) setMap(result); })
      .catch(() => { if (!controller.signal.aborted) setError(true); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [productId, revision, refreshKey, location, mode]);

  const currentMap = map?.product_id === productId ? map : null;
  const activeMap = currentMap && sourceIds ? {
    ...currentMap,
    groups: currentMap.groups.filter(group => sourceIds.includes(group.source_id)),
    components: currentMap.components.filter(node => sourceIds.includes(node.source_id)),
    edges: currentMap.edges.filter(edge => sourceIds.includes(edge.source_id)),
    inventory: currentMap.inventory?.filter(item => sourceIds.includes(item.source_id)),
  } : currentMap;
  const diagram = activeMap && repository ? {
    ...activeMap, groups: activeMap.groups.filter(group => group.id === repository),
    components: activeMap.components.filter(node => node.group_id === repository),
    inventory: activeMap.inventory?.filter(item => activeMap.groups.some(group => group.id === repository && group.source_id === item.source_id)),
    edges: activeMap.edges.filter(edge => activeMap.components.some(node => node.group_id === repository && node.id === edge.from_id)
      && activeMap.components.some(node => node.group_id === repository && node.id === edge.to_id)),
  } : activeMap;
  const save = async () => {
    if (!diagram?.components.length || !saveName.trim()) return;
    const sources = diagram.groups.map(group => group.source_id).sort();
    const key = JSON.stringify([productId, saveName.trim(), sources]);
    const id = saveRequest?.key === key ? saveRequest.id : crypto.randomUUID();
    setSaveRequest({ key, id }); setSaving(true); setSaveStatus('');
    try { await saveArchitectureView(productId, id, saveName.trim(), sources); setSaveStatus('Saved under Product Architecture. This view follows the latest authorized index.'); onSaved?.(); }
    catch { setSaveStatus('The view could not be saved. Refresh the map and try again.'); }
    finally { setSaving(false); }
  };
  const selected = activeMap?.components.find(component => component.id === selection && (!repository || component.group_id === repository));
  const sourceUrl = selected ? sourceFileUrl(activeMap?.groups.find(group => group.id === selected.group_id)?.source_url, selected.file, selected.analyzed_revision, selected.line) : null;
  const selectedCalls = activeMap?.edges.filter(edge => edge.from_id === selected?.id || (selected?.type === 'file' &&
    activeMap.components.some(node => node.id === edge.from_id && node.source_id === selected.source_id && node.file === selected.file))) ?? [];
  const groups = activeMap?.groups.filter(group => !repository || group.id === repository) ?? [];
  return <section aria-label="Explore Product architecture" className="mb-6">
    <Card>
      <div className="flex items-center justify-between gap-3">
        <div><h2 className="text-lg font-semibold">Architecture</h2>
          <p className="text-sm">Explore the repository’s modules, open their files, and inspect recorded code dependencies.</p></div>
        <Button type="button" variant="secondary" size="sm" onClick={() => onRefresh ? onRefresh() : setRevision(value => value + 1)}>Refresh map</Button>
      </div>
      {loading && <p aria-live="polite">Loading architecture…</p>}
      {error && <Alert variant="warning" title="Architecture unavailable">The map could not be checked. Retry; this is not an empty architecture.</Alert>}
      <div className="mt-4 flex flex-wrap items-center gap-3 text-sm">
        <Button variant="secondary" onClick={() => { setLocation({ path: '' }); setMode('overview'); }}>All modules</Button>
        {location.path && <>
          <span className="break-all">{location.path}</span>
          <Button variant="secondary" onClick={() => { setLocation({ ...location, path: location.path.split('/').slice(0, -1).join('/') }); setMode('overview'); }}>Parent directory</Button>
          <Button variant="secondary" onClick={() => setMode(mode === 'overview' ? 'calls' : 'overview')}>{mode === 'overview' ? 'Inspect calls in this module' : 'Browse module files'}</Button>
        </>}
      </div>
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
        {sourceIds && sourceIds.some(id => !currentMap?.groups.some(group => group.source_id === id)) &&
          <p role="status">Some saved repositories are no longer available in the current index.</p>}
        {diagram && <>
          {mode === 'overview' && diagram.inventory ? <>
            <p className="mt-3 text-sm text-gray-600 dark:text-gray-400">Open a module to explore its indexed files and recorded calls. File counts include tests. Guides explain documented responsibilities and workflows.</p>
            <ArchitectureInventory map={diagram} onDirectory={(sourceId, path) => { setLocation({ sourceId, path }); setSelection(null); }} onFile={setSelection} />
          </> : <ArchitectureDiagram map={diagram} selected={selection} onSelect={setSelection} />}
        </>}
        {(mode === 'calls' || !activeMap.inventory) && !!diagram?.components.length && <form className="my-3 flex flex-wrap items-center gap-2" onSubmit={event => { event.preventDefault(); void save(); }}>
          <input aria-label="Architecture view name" placeholder="View name" maxLength={120} value={saveName} disabled={saving}
            onChange={event => setSaveName(event.target.value)} className="rounded border px-3 py-2 dark:bg-gray-900" />
          <Button type="submit" variant="secondary" disabled={saving || !saveName.trim()}>{saving ? 'Saving…' : 'Save view'}</Button>
        </form>}
        {saveStatus && <p role="status" className="mb-3 text-sm">{saveStatus}</p>}
        <div className={`grid min-w-0 gap-4 ${mode === 'calls' || !activeMap.inventory ? 'md:grid-cols-2' : ''}`}>
          {(mode === 'calls' || !activeMap.inventory) && <div aria-label="Architecture components" className="max-h-80 overflow-y-auto">
            {groups.map(group => <div key={group.id} className="mt-4">
              <h4 className="flex items-center gap-2 font-semibold"><AssetTypeIcon type="repo" /> {sourceLabel(group.name)}</h4>
              <details className="text-sm"><summary className="cursor-pointer">Indexed revision</summary><p className="break-all">{group.analyzed_revision}</p></details>
              <p className="text-sm"><IndexedAt value={group.indexed_at} /></p>
              <ul>{activeMap.components.filter(component => component.group_id === group.id).map(component =>
                <li key={component.id}><Button type="button" variant="ghost" onClick={() => setSelection(component.id)}
                  className="max-w-full break-all text-left" aria-pressed={selection === component.id}>{component.name} <Badge variant="info">{component.type}</Badge></Button></li>)}</ul>
            </div>)}
          </div>}
          <div aria-live="polite" className="min-w-0 break-words">
            {selected ? <article aria-label="Component evidence">
              <h4 className="font-semibold">{selected.name}</h4>
              <p>{selected.responsibility}</p>
              <p className="text-sm break-all">{selected.file}{selected.line ? `:${selected.line}` : ''}</p>
              {sourceUrl && <a href={sourceUrl} target="_blank" rel="noopener noreferrer" className="mt-2 inline-block text-blue-600 underline dark:text-blue-400">Open file at indexed revision</a>}
              <details className="mt-3 text-sm"><summary className="cursor-pointer">Source details</summary>
              <p className="break-all">{selected.file}{selected.line ? `:${selected.line}` : ''} · Source {selected.source_id} · analyzed revision {selected.analyzed_revision} · {selected.origin}</p>
              <h5 className="font-semibold">Source evidence</h5>
              <ol>{selected.evidence_refs.map((ref, index) => <li key={`${ref.version_id}:${ref.start}:${index}`}>
                {ref.object_key}: version {ref.version_id}, bytes {ref.start}–{ref.end}
              </li>)}</ol>
              </details>
              {(mode === 'calls' || !activeMap.inventory) && <><h5 className="mt-3 font-semibold">Calls from this component</h5>
              <ul>{selectedCalls.map(edge => {
                const related = activeMap.components.find(component => component.id === edge.to_id);
                return related && <li key={edge.id}><Button type="button" variant="ghost" onClick={() => setSelection(related.id)}>
                  Follow call to {related.name}</Button></li>;
              })}</ul>
              {!selectedCalls.length && <p>No outgoing calls are shown in this map.</p>}</>}
              {selected.type !== 'file' && <ProductComponentTrace key={selected.id} productId={productId} target={selected.record_id} sourceId={selected.source_id} revision={selected.analyzed_revision} />}
            </article> : !activeMap.inventory && activeMap.components.length > 0 && <p>Select a component to inspect its responsibility, evidence and supported calls.</p>}
          </div>
        </div>
      </>}
    </Card>
  </section>;
}
