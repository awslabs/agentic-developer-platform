import JiraContextSources from './JiraContextSources';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { LineIcon } from '@/components/ui/LineIcon';
import { ProviderIcon } from '@/components/ui/ProviderIcon';
import { bindProductSource, confirmRepository, getProduct, inspectProductPipelines, inspectProductSource, listProductSources, listSourceBindings, previewRepository, productReceipt, repositoryOptions, startOnboarding, type ProductSource, type RepositoryPlan, type SourceBinding, type SourceResource } from '@/services/products';

type Props = { productId: string; projectId: string; onSaved: () => void; section?: 'basic' | 'advanced' };

function providerLabel(provider: string) {
  switch (provider.toLowerCase()) {
    case 'github': return 'GitHub';
    case 'aws': return 'AWS';
    default: return provider;
  }
}

export default function ProductSources({ productId, projectId, onSaved, section }: Props) {
  const scope = `${productId}:${projectId}`;
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const loadVersion = useRef(0);
  const pipelineVersion = useRef(0);
  const [sources, setSources] = useState<ProductSource[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [selected, setSelected] = useState<ProductSource | null>(null);
  const [pipelineSelection, setPipelineSelection] = useState<{ repositoryId: string; source: ProductSource } | null>(null);
  const [bindings, setBindings] = useState<SourceBinding[]>([]);
  const [coverage, setCoverage] = useState<'loading' | 'ready' | 'unavailable'>('loading');
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [environmentName, setEnvironmentName] = useState('');
  const [environmentClass, setEnvironmentClass] = useState<'development' | 'test' | 'staging' | 'production' | 'other'>('development');
  const [repositoryName, setRepositoryName] = useState('');
  const [documentPaths, setDocumentPaths] = useState<Record<string, string>>({});
  const [repositoryVisibility, setRepositoryVisibility] = useState<'private' | 'public' | 'internal'>('private');
  const [repositoryPreview, setRepositoryPreview] = useState<{ id: string; sessionId: string; revision: number; plan: RepositoryPlan; protections: Record<string, unknown>; receipt: string } | null>(null);
  const pending = useRef<{ resource: SourceResource; source: ProductSource; revision: number; receipt: string; environmentName: string; environmentClass: string } | null>(null);

  const load = useCallback(async () => {
    const version = ++loadVersion.current;
    ++pipelineVersion.current;
    setBusy(false);
    setCoverage('loading');
    setSelected(null);
    setPipelineSelection(null);
    setSources([]);
    setNextCursor(null);
    setBindings([]);
    setMessage('');
    setRepositoryPreview(null);
    setDocumentPaths({});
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
    setRepositoryPreview(null);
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
    ++pipelineVersion.current;
    setSelected(null);
    setPipelineSelection(null);
    setMessage('');
    setRepositoryPreview(null);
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

  async function inspectPipelines(repository: SourceResource) {
    if (!selected || busy) return;
    const version = loadVersion.current;
    const request = ++pipelineVersion.current;
    setPipelineSelection(null);
    try {
      const page = await inspectProductPipelines(productId, projectId, selected.connection_ref, repository.native_id);
      if (scopeRef.current === scope && loadVersion.current === version && pipelineVersion.current === request && page.items[0]) {
        setPipelineSelection({ repositoryId: repository.native_id, source: page.items[0] });
      }
    } catch {
      if (scopeRef.current === scope && loadVersion.current === version && pipelineVersion.current === request) {
        setMessage('Pipeline read access unavailable. Existing repository selection remains available.');
      }
    }
  }

  async function morePipelines() {
    if (!pipelineSelection?.source.resource_cursor || busy) return;
    const version = loadVersion.current;
    const request = pipelineVersion.current;
    setBusy(true);
    try {
      const { repositoryId, source } = pipelineSelection;
      const page = await inspectProductPipelines(productId, projectId, source.connection_ref, repositoryId, source.resource_cursor);
      if (scopeRef.current !== scope || loadVersion.current !== version || pipelineVersion.current !== request) return;
      const next = page.items[0];
      if (!next || next.coverage === 'denied' || next.coverage === 'unavailable') {
        setPipelineSelection(null);
        setMessage('Pipeline read access changed. Inspect the repository again.');
        return;
      }
      setPipelineSelection({ repositoryId, source: { ...next, resources: [...(source.resources ?? []), ...(next.resources ?? [])] } });
    } catch {
      if (scopeRef.current === scope && pipelineVersion.current === request) setPipelineSelection(null);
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

  async function connectDocument(source: ProductSource, repository: SourceResource) {
    const path = documentPaths[repository.native_id]?.trim();
    if (!path || busy || pending.current || source.connection_ref.kind !== 'github_installation') return;
    const version = loadVersion.current;
    setBusy(true);
    setMessage('');
    try {
      const current = await getProduct(productId, projectId);
      if (scopeRef.current !== scope || loadVersion.current !== version) return;
      const resource: SourceResource = { kind: 'document', name: path, namespace: repository.namespace,
        native_id: `${repository.native_id}:${path}`, repository_id: repository.native_id, source_revision: '' };
      const write = { resource, source, revision: current.revision, receipt: productReceipt(), environmentName: '', environmentClass };
      pending.current = write;
      await submit(write);
    } catch {
      if (scopeRef.current === scope && loadVersion.current === version) setMessage('Could not connect the document. Check the saved sources before retrying.');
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
        ...(resource.kind === 'pipeline' ? { repository_id: resource.repository_id, source_revision: resource.source_revision } : {}),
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

  const accepts = (kind: string) => !section || (section === 'basic' ? ['repository', 'tracker', 'document'] : ['environment', 'pipeline', 'support']).includes(kind);
  const hasAdapter = (kind: string) => sources.some((source) => source.capabilities.includes(kind));

  async function prepareRepository(source: ProductSource, resource: SourceResource) {
    if (busy || source.connection_ref.kind !== 'github_installation' || !repositoryName.trim()) return;
    const version = loadVersion.current;
    setBusy(true);
    setMessage('');
    setRepositoryPreview(null);
    try {
      const profile = await getProduct(productId, projectId);
      const session = await startOnboarding(productId, projectId, profile.revision);
      const options = await repositoryOptions(productId, projectId, session.id, source.connection_ref.id, resource.native_id);
      const plan: RepositoryPlan = { connection_ref: { kind: 'github_installation', id: source.connection_ref.id },
        owner_native_id: options.owner_native_id, name: repositoryName.trim(), visibility: repositoryVisibility,
        template_ref: options.template_ref, protections_ref: options.protections_ref, confirmed: false };
      const saved = await previewRepository(productId, projectId, session.id, profile.revision, plan, productReceipt());
      if (scopeRef.current === scope && loadVersion.current === version) {
        setRepositoryPreview({ id: saved.id, sessionId: session.id, revision: saved.revision, plan: saved.repository_plan,
          protections: options.protections, receipt: productReceipt() });
      }
    } catch {
      if (scopeRef.current === scope && loadVersion.current === version) setMessage('Repository template or protections changed or cannot be read. Nothing was created.');
    } finally {
      if (scopeRef.current === scope && loadVersion.current === version) setBusy(false);
    }
  }

  async function createRepository() {
    if (busy || !repositoryPreview) return;
    const version = loadVersion.current;
    setBusy(true);
    try {
      const outcome = await confirmRepository(productId, projectId, repositoryPreview.sessionId, repositoryPreview.revision,
        repositoryPreview.id, repositoryPreview.plan, repositoryPreview.receipt);
      if (scopeRef.current === scope && loadVersion.current === version) {
        setRepositoryPreview(null);
        setMessage(outcome.state === 'succeeded' && outcome.repository
          ? `Repository created with native ID ${outcome.repository.native_id}.`
          : 'Repository outcome is uncertain. Inspect the saved operation before trying again; do not start a new creation.');
        onSaved();
      }
    } catch (failure) {
      if (scopeRef.current === scope && loadVersion.current === version) {
        const status = (failure as { status?: number }).status;
        if (status === 409 || status === 412) {
          setRepositoryPreview(null);
          setMessage('Repository plan or source changed. Refresh and preview again; no new repository was created.');
        } else setMessage('Repository outcome is uncertain. Inspect saved operations before trying again.');
      }
    } finally {
      if (scopeRef.current === scope && loadVersion.current === version) setBusy(false);
    }
  }

  return <section aria-label="Project sources" className="blueprint-card product-card product-sources space-y-3">
    <h2 className="text-xl font-semibold">{section === 'basic' ? 'Connections' : section === 'advanced' ? 'Environments & delivery' : 'Existing Project sources'}</h2>
    {section !== 'advanced' && <JiraContextSources key={scope} productId={productId} projectId={projectId} onSaved={onSaved} />}
    <p>Choose from your organization’s connected tools. You can save your product and connect tools later.</p>
    {coverage === 'loading' && <p role="status">Checking authorized connections…</p>}
    {coverage === 'unavailable' && <p role="alert">Sources unavailable. Retry or check your connections; Product saving remains available.</p>}
    {coverage === 'ready' && !sources.length && !nextCursor && <p>No connected sources yet. <Link to="/settings/connections">Connect a source</Link> or <Link to="/settings/credentials/aws/connect">verify an AWS connection</Link>.</p>}
    {coverage === 'ready' && sources.map((source) => <div className="product-connection" key={`${source.connection_ref.kind}:${source.connection_ref.id}`}>
      <button type="button" aria-expanded={selected?.connection_ref.kind === source.connection_ref.kind && selected.connection_ref.id === source.connection_ref.id}
        onClick={() => void inspect(source)}>
        <span className="product-connection-identity">
          <span className="product-provider-icon"><ProviderIcon provider={source.provider} /></span>
          <span className="product-connection-copy"><span>Inspect {source.label}</span><span className="product-provider-label">{providerLabel(source.provider)}</span></span>
        </span>
        <LineIcon className="h-4 w-4 shrink-0"><path d="m9 5 7 7-7 7" /></LineIcon>
      </button>
    </div>)}
    {coverage === 'ready' && nextCursor && <button type="button" disabled={busy} onClick={() => void moreConnections()}>More connections</button>}
    {coverage === 'ready' && nextCursor && <p>Other connections may have additional adapters; load them to check coverage.</p>}
    {section !== 'basic' && coverage === 'ready' && !nextCursor && !hasAdapter('pipeline') && <p>Pipeline selection unavailable: connect a supported existing pipeline adapter when available. No pipeline will be created.</p>}
    {section !== 'basic' && coverage === 'ready' && !nextCursor && !hasAdapter('support') && <p>Support selection unavailable: connect a supported existing support adapter when available.</p>}
    {selected && <div aria-label="Source coverage" className="product-source-results">
      <p className="flex items-center gap-2"><ProviderIcon provider={selected.provider} /><span>{selected.label} · {providerLabel(selected.provider)} · {selected.coverage} coverage · {selected.health}</span></p>
      {selected.coverage === 'partial' && <p>Only listed native IDs are covered. Verify other regions or add a supported adapter before selecting them.</p>}
      {(selected.coverage === 'unavailable' || selected.coverage === 'denied') && <p role="alert">Connection metadata unavailable. Verify or reconnect before selecting; Product saving remains available.</p>}
      {selected.resources?.filter(resource => accepts(resource.kind) || (section === 'advanced' && resource.kind === 'repository')).map((resource) => <div className="product-source-resource" key={`${resource.kind}:${resource.namespace}:${resource.native_id}:${resource.source_revision}`}>
        <p>{resource.kind}: {resource.name}</p><details><summary>Source identity</summary><p>{resource.native_id}</p></details>
        {resource.verified_environment && <p>Verified account {resource.verified_environment.account_id} · role {resource.verified_environment.role_ref} · regions {resource.verified_environment.regions.join(', ')}</p>}
        {resource.kind === 'environment' && <>
          <label>Environment name <input value={environmentName} onChange={(event) => setEnvironmentName(event.target.value)} /></label>
          <label>Environment class <select value={environmentClass} onChange={(event) => setEnvironmentClass(event.target.value as typeof environmentClass)}>
            {(['development', 'test', 'staging', 'production', 'other'] as const).map((kind) => <option key={kind} value={kind}>{kind}</option>)}
          </select></label>
        </>}
        {accepts(resource.kind) && <button type="button" disabled={busy || (resource.kind === 'environment' && !environmentName.trim())} onClick={() => void choose(selected, resource)}>Select {resource.kind}</button>}
        {resource.kind === 'repository' && selected.connection_ref.kind === 'github_installation' &&
          <button type="button" disabled={busy} onClick={() => void inspectPipelines(resource)}>Inspect existing pipelines</button>}
        {section !== 'advanced' && resource.kind === 'repository' && selected.connection_ref.kind === 'github_installation' &&
          <button type="button" disabled={busy || !repositoryName.trim()} onClick={() => void prepareRepository(selected, resource)}>Preview creation from this template</button>}
        {section !== 'advanced' && resource.kind === 'repository' && selected.connection_ref.kind === 'github_installation' &&
          <details><summary>Connect a financial document</summary>
            <p>Choose a JSON financial plan in this repository. Review its suggested amount and date in Financials.</p>
            <label>Document path in {resource.name}<input placeholder="plans/financials.json" maxLength={400}
              value={documentPaths[resource.native_id] ?? ''} disabled={busy || !!pending.current}
              onChange={event => setDocumentPaths(current => ({ ...current, [resource.native_id]: event.target.value }))} /></label>
            <button type="button" disabled={busy || !!pending.current || !documentPaths[resource.native_id]?.trim()}
              onClick={() => void connectDocument(selected, resource)}>Connect document from {resource.name}</button>
          </details>}
      </div>)}
      {selected.resource_cursor && <button type="button" disabled={busy} onClick={() => void moreResources()}>More resources</button>}
    </div>}
    {pipelineSelection && <div aria-label="Existing pipelines">
      <p>Existing pipelines for repository {pipelineSelection.repositoryId} · {pipelineSelection.source.coverage} coverage</p>
      {(pipelineSelection.source.coverage === 'denied' || pipelineSelection.source.coverage === 'unavailable') && <p role="alert">Pipeline read access unavailable; no provider configuration changed.</p>}
      {pipelineSelection.source.resources?.map((resource) => <div key={`${resource.native_id}:${resource.source_revision}`}>
        <p>pipeline: {resource.name} · {resource.native_id}</p>
        <button type="button" disabled={busy} onClick={() => void choose(pipelineSelection.source, resource)}>Select pipeline</button>
      </div>)}
      {pipelineSelection.source.resource_cursor && <button type="button" disabled={busy} onClick={() => void morePipelines()}>More pipelines</button>}
    </div>}
    {section !== 'advanced' && selected?.connection_ref.kind === 'github_installation' && <div>
      <label>New repository name <input value={repositoryName} onChange={(event) => { setRepositoryName(event.target.value); setRepositoryPreview(null); }} /></label>
      <label>Visibility <select value={repositoryVisibility} onChange={(event) => { setRepositoryVisibility(event.target.value as typeof repositoryVisibility); setRepositoryPreview(null); }}>
        <option value="private">Private</option><option value="public">Public</option><option value="internal">Internal</option>
      </select></label>
    </div>}
    {repositoryPreview && <div aria-label="Repository creation preview">
      <p>Owner ID {repositoryPreview.plan.owner_native_id} · {repositoryPreview.plan.name} · {repositoryPreview.plan.visibility}</p>
      <p>Template ID {repositoryPreview.plan.template_ref.record_id} at {repositoryPreview.plan.template_ref.record_revision}</p>
      <p>Protections revision {repositoryPreview.plan.protections_ref.record_revision}</p>
      <pre>{JSON.stringify(repositoryPreview.protections, null, 2)}</pre>
      <button type="button" disabled={busy} onClick={() => void createRepository()}>Confirm and create this repository</button>
    </div>}
    {bindings.map((binding) => <p key={binding.id}>{binding.selection ? `${binding.selection.kind}: ${binding.selection.native_id}` : 'Restricted source'} · {binding.status}</p>)}
    {message && <p role="status">{message}</p>}
    {pending.current && <button type="button" disabled={busy} onClick={() => void submit(pending.current!)}>Check source selection</button>}
    <button type="button" onClick={() => void load()}>Refresh sources</button>
  </section>;
}
