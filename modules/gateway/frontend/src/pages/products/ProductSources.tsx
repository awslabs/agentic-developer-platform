import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { bindProductSource, getProduct, inspectProductSource, listProductSources, listSourceBindings, productReceipt, type ProductSource, type SourceBinding, type SourceResource } from '@/services/products';

type Props = { productId: string; projectId: string; onSaved: () => void };

export default function ProductSources({ productId, projectId, onSaved }: Props) {
  const scope = `${productId}:${projectId}`;
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const loadVersion = useRef(0);
  const [sources, setSources] = useState<ProductSource[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [selected, setSelected] = useState<ProductSource | null>(null);
  const [bindings, setBindings] = useState<SourceBinding[]>([]);
  const [coverage, setCoverage] = useState<'loading' | 'ready' | 'unavailable'>('loading');
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [environmentName, setEnvironmentName] = useState('');
  const [environmentClass, setEnvironmentClass] = useState<'development' | 'test' | 'staging' | 'production' | 'other'>('development');
  const pending = useRef<{ resource: SourceResource; source: ProductSource; revision: number; receipt: string; environmentName: string; environmentClass: string } | null>(null);

  const load = useCallback(async () => {
    const version = ++loadVersion.current;
    setBusy(false);
    setCoverage('loading');
    setSelected(null);
    setSources([]);
    setNextCursor(null);
    setBindings([]);
    setMessage('');
    try {
      const [page, saved] = await Promise.all([listProductSources(productId, projectId), listSourceBindings(productId, projectId)]);
      if (scopeRef.current !== scope || loadVersion.current !== version) return;
      setSources(page.items);
      setNextCursor(page.next_cursor);
      setBindings(saved.items);
      setCoverage('ready');
    } catch {
      if (scopeRef.current === scope && loadVersion.current === version) setCoverage('unavailable');
    }
  }, [productId, projectId, scope]);

  useEffect(() => {
    pending.current = null;
    void load();
  }, [load]);

  async function moreConnections() {
    if (!nextCursor || busy) return;
    const version = loadVersion.current;
    setBusy(true);
    try {
      const page = await listProductSources(productId, projectId, nextCursor);
      if (scopeRef.current !== scope || loadVersion.current !== version) return;
      setSources((previous) => [...previous, ...page.items]);
      setNextCursor(page.next_cursor);
    } catch {
      if (scopeRef.current === scope) void load();
    } finally {
      if (scopeRef.current === scope) setBusy(false);
    }
  }

  async function inspect(source: ProductSource) {
    const version = loadVersion.current;
    setSelected(null);
    setMessage('');
    try {
      const page = await inspectProductSource(productId, projectId, source.connection_ref);
      if (scopeRef.current === scope && loadVersion.current === version) setSelected(page.items[0] ?? null);
    } catch {
      if (scopeRef.current === scope && loadVersion.current === version) setMessage('Source access changed or discovery is unavailable. Refresh choices or reconnect.');
    }
  }

  async function moreResources() {
    if (!selected?.resource_cursor || busy) return;
    const version = loadVersion.current;
    setBusy(true);
    try {
      const page = await inspectProductSource(productId, projectId, selected.connection_ref, selected.resource_cursor);
      if (scopeRef.current !== scope || loadVersion.current !== version) return;
      const next = page.items[0];
      if (!next || next.connection_ref.id !== selected.connection_ref.id || next.coverage === 'denied' || next.coverage === 'unavailable') {
        setSelected(null);
        setMessage('Source access changed. Refresh choices or reconnect.');
        return;
      }
      setSelected((current) => current?.connection_ref.id === next.connection_ref.id
        ? { ...next, resources: [...(current.resources ?? []), ...(next.resources ?? [])] } : current);
    } catch {
      if (scopeRef.current === scope) {
        setSelected(null);
        setMessage('Source access changed. Refresh choices or reconnect.');
      }
    } finally {
      if (scopeRef.current === scope) setBusy(false);
    }
  }

  async function choose(source: ProductSource, resource: SourceResource) {
    if (busy || !source.resources?.some((item) => item.kind === resource.kind && item.native_id === resource.native_id
      && item.namespace === resource.namespace && item.source_revision === resource.source_revision)) return;
    const version = loadVersion.current;
    setBusy(true);
    setMessage('');
    try {
      const current = await getProduct(productId, projectId);
      if (scopeRef.current !== scope || loadVersion.current !== version || current.project_id !== projectId) return;
      const write = { resource, source, revision: current.revision, receipt: productReceipt(), environmentName: environmentName.trim(), environmentClass };
      pending.current = write;
      await submit(write);
    } catch {
      if (scopeRef.current === scope && loadVersion.current === version) setMessage('Could not confirm the latest Project revision. No source was selected.');
    } finally {
      if (scopeRef.current === scope && loadVersion.current === version) setBusy(false);
    }
  }

  async function submit(write: NonNullable<typeof pending.current>) {
    const version = loadVersion.current;
    setBusy(true);
    try {
      const { source, resource } = write;
      const saved = await bindProductSource(productId, projectId, write.revision, {
        kind: resource.kind, provider: source.provider, namespace: resource.namespace, native_id: resource.native_id,
        connection_ref: source.connection_ref,
        ...(resource.kind === 'environment' ? { environment: {
          name: write.environmentName, environment_class: write.environmentClass, production: write.environmentClass === 'production',
        } } : {}),
      }, write.receipt);
      const readback = await listSourceBindings(productId, projectId);
      if (scopeRef.current !== scope || loadVersion.current !== version) return;
      setBindings(readback.items);
      if (readback.items.some((binding) => binding.id === saved.id && binding.project_id === projectId)) {
        pending.current = null;
        setMessage(`Selected ${resource.kind} for this Project.`);
        onSaved();
      } else {
        setMessage('Source write outcome is unknown. Check the saved Project before retrying the same selection.');
      }
    } catch {
      if (scopeRef.current === scope && loadVersion.current === version) setMessage('Source write outcome is unknown. Check saved bindings before retrying with the same request.');
    } finally {
      if (scopeRef.current === scope && loadVersion.current === version) setBusy(false);
    }
  }

  const hasAdapter = (kind: string) => sources.some((source) => source.capabilities.includes(kind));
  return <section aria-label="Project sources" className="space-y-2 rounded-lg border p-4">
    <h2 className="text-xl font-semibold">Existing Project sources</h2>
    <p>Sources are read-only until you choose a discovered native ID. Product saving does not require a source.</p>
    {coverage === 'loading' && <p role="status">Checking authorized connections…</p>}
    {coverage === 'unavailable' && <p role="alert">Sources unavailable. Retry or check your connections; Product saving remains available.</p>}
    {coverage === 'ready' && !sources.length && !nextCursor && <p>No connected sources yet. <Link to="/settings/connections">Connect a source</Link> or <Link to="/settings/credentials/aws/connect">verify an AWS connection</Link>.</p>}
    {coverage === 'ready' && sources.map((source) => <div key={`${source.connection_ref.kind}:${source.connection_ref.id}`}>
      <button type="button" onClick={() => void inspect(source)}>Inspect {source.label} · {source.provider}</button>
    </div>)}
    {coverage === 'ready' && nextCursor && <button type="button" disabled={busy} onClick={() => void moreConnections()}>More connections</button>}
    {coverage === 'ready' && nextCursor && <p>Other connections may have additional adapters; load them to check coverage.</p>}
    {coverage === 'ready' && !nextCursor && !hasAdapter('pipeline') && <p>Pipeline selection unavailable: connect a supported existing pipeline adapter when available. No pipeline will be created.</p>}
    {coverage === 'ready' && !nextCursor && !hasAdapter('support') && <p>Support selection unavailable: connect a supported existing support adapter when available.</p>}
    {selected && <div aria-label="Source coverage">
      <p>{selected.label} · {selected.provider} · {selected.coverage} coverage · {selected.health}</p>
      {selected.coverage === 'partial' && <p>Only listed native IDs are covered. Verify other regions or add a supported adapter before selecting them.</p>}
      {(selected.coverage === 'unavailable' || selected.coverage === 'denied') && <p role="alert">Connection metadata unavailable. Verify or reconnect before selecting; Product saving remains available.</p>}
      {selected.resources?.map((resource) => <div key={`${resource.kind}:${resource.namespace}:${resource.native_id}:${resource.source_revision}`}>
        <p>{resource.kind}: {resource.name} · {resource.native_id}</p>
        {resource.verified_environment && <p>Verified account {resource.verified_environment.account_id} · role {resource.verified_environment.role_ref} · regions {resource.verified_environment.regions.join(', ')}</p>}
        {resource.kind === 'environment' && <>
          <label>Environment name <input value={environmentName} onChange={(event) => setEnvironmentName(event.target.value)} /></label>
          <label>Environment class <select value={environmentClass} onChange={(event) => setEnvironmentClass(event.target.value as typeof environmentClass)}>
            {(['development', 'test', 'staging', 'production', 'other'] as const).map((kind) => <option key={kind} value={kind}>{kind}</option>)}
          </select></label>
        </>}
        <button type="button" disabled={busy || (resource.kind === 'environment' && !environmentName.trim())} onClick={() => void choose(selected, resource)}>Select {resource.kind}</button>
      </div>)}
      {selected.resource_cursor && <button type="button" disabled={busy} onClick={() => void moreResources()}>More resources</button>}
    </div>}
    {bindings.map((binding) => <p key={binding.id}>{binding.selection ? `${binding.selection.kind}: ${binding.selection.native_id}` : 'Restricted source'} · {binding.status}</p>)}
    {message && <p role="status">{message}</p>}
    {pending.current && <button type="button" disabled={busy} onClick={() => void submit(pending.current!)}>Check source selection</button>}
    <button type="button" onClick={() => void load()}>Refresh sources</button>
  </section>;
}
