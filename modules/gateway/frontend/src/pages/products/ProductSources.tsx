import JiraContextSources from './JiraContextSources';
import ProductConnectionSetup from './ProductConnectionSetup';
import { isConnectionService } from '@/services/productConnectionSetup';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { LineIcon } from '@/components/ui/LineIcon';
import { ProviderIcon } from '@/components/ui/ProviderIcon';
import { bindProductSource, confirmRepository, getProduct, inspectProductPipelines, inspectProductSource, listProductSources, listSourceBindings, previewRepository, productReceipt, repositoryOptions, startOnboarding, type ProductSource, type RepositoryPlan, type SourceBinding, type SourceResource } from '@/services/products';

type Props = { productId: string; projectId: string; onSaved: () => void; section?: 'basic' | 'advanced' };

const connectionKey = (source: ProductSource) => `connection:${source.connection_ref.kind}:${source.connection_ref.id}`;
const resourceKey = (resource: SourceResource) => `resource:${resource.kind}:${resource.namespace}:${resource.native_id}`;

function selectionFailure(error: unknown): string | undefined {
  if (!error || typeof error !== 'object') return;
  const failure = error as { status?: number; detail?: { code?: string } };
  switch (failure.status) {
    case 403: return 'You do not have permission to add this source. Ask the product owner to check your access.';
    case 404: return 'This connection or source is no longer available to you. Refresh sources or reconnect.';
    case 409: return failure.detail?.code === 'connection_not_verified'
      ? 'Verify this connection before adding its sources.'
      : 'This source changed or conflicts with an existing connection. Refresh sources and review the selection.';
    case 412: return 'The product changed while adding this source. Select it again to use the latest version.';
    case 422: return 'The source details could not be accepted. Check the selection and try again.';
    case 428: return 'Could not confirm the product version. Refresh sources and try again.';
  }
}

function providerLabel(provider: string) {
  switch (provider.toLowerCase()) {
    case 'github': return 'GitHub';
    case 'aws': return 'AWS';
    default: return provider;
  }
}

export default function ProductSources({ productId, projectId, onSaved, section }: Props) {
  const [searchParams, setSearchParams] = useSearchParams();
  const requestedService = searchParams.get('connection_setup');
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
  const [feedbackFor, setFeedbackFor] = useState<string | null>(null);
  const feedbackRef = useRef<HTMLDivElement>(null);
  const [addingConnection, setAddingConnection] = useState(isConnectionService(requestedService));
  const [jiraRevision, setJiraRevision] = useState(0);
  const addConnectionButton = useRef<HTMLButtonElement>(null);
  const [inspecting, setInspecting] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [environmentName, setEnvironmentName] = useState('');
  const [environmentClass, setEnvironmentClass] = useState<'development' | 'test' | 'staging' | 'production' | 'other'>('development');
  const [repositoryName, setRepositoryName] = useState('');
  const [documentPaths, setDocumentPaths] = useState<Record<string, string>>({});
  const [repositoryVisibility, setRepositoryVisibility] = useState<'private' | 'public' | 'internal'>('private');
  const [repositoryPreview, setRepositoryPreview] = useState<{ id: string; sessionId: string; revision: number; plan: RepositoryPlan; protections: Record<string, unknown>; receipt: string } | null>(null);
  const pending = useRef<{ resource: SourceResource; source: ProductSource; revision: number; receipt: string; environmentName: string; environmentClass: string } | null>(null);

  useEffect(() => {
    if (message) feedbackRef.current?.scrollIntoView?.({ block: 'nearest' });
  }, [message, feedbackFor]);

  useEffect(() => {
    if (isConnectionService(requestedService)) setAddingConnection(true);
  }, [requestedService]);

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
    setFeedbackFor(null);
    setInspecting(null);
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
    if (busy || inspecting) return;
    const version = loadVersion.current;
    ++pipelineVersion.current;
    setSelected(null);
    setPipelineSelection(null);
    setFeedbackFor(connectionKey(source));
    setInspecting(connectionKey(source));
    setMessage('Loading sources…');
    setRepositoryPreview(null);
    try {
      const page = await inspectProductSource(productId, projectId, source.connection_ref);
      if (scopeRef.current === scope && loadVersion.current === version) {
        setSelected(page.items[0] ?? null);
        setMessage(page.items[0]?.resources?.length ? '' : 'No sources are available from this connection. Check its access or refresh to try again.');
      }
    } catch {
      if (scopeRef.current === scope && loadVersion.current === version) setMessage('Source access changed or discovery is unavailable. Refresh choices or reconnect.');
    } finally {
      if (scopeRef.current === scope && loadVersion.current === version) setInspecting(null);
    }
  }

  async function moreResources() {
    if (!selected?.resource_cursor || busy) return;
    const version = loadVersion.current;
    setBusy(true);
    setFeedbackFor(connectionKey(selected));
    setMessage('Loading more sources…');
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
      setMessage('');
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
    setFeedbackFor(resourceKey(repository));
    setMessage('Loading pipelines…');
    try {
      const page = await inspectProductPipelines(productId, projectId, selected.connection_ref, repository.native_id);
      if (scopeRef.current === scope && loadVersion.current === version && pipelineVersion.current === request) {
        setPipelineSelection(page.items[0] ? { repositoryId: repository.native_id, source: page.items[0] } : null);
        setMessage(page.items[0]?.resources?.length ? '' : 'No pipelines are available for this repository.');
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
    const repository = selected?.resources?.find(resource => resource.kind === 'repository' && resource.native_id === pipelineSelection.repositoryId);
    setFeedbackFor(repository ? resourceKey(repository) : null);
    setMessage('Loading more pipelines…');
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
      setMessage('');
    } catch {
      if (scopeRef.current === scope && pipelineVersion.current === request) {
        setPipelineSelection(null);
        setMessage('Could not load more pipelines. Inspect the repository again to retry.');
      }
    } finally {
      if (scopeRef.current === scope) setBusy(false);
    }
  }

  async function choose(source: ProductSource, resource: SourceResource) {
    if (busy || !source.resources?.some((item) => item.kind === resource.kind && item.native_id === resource.native_id
      && item.namespace === resource.namespace && item.source_revision === resource.source_revision)) return;
    const version = loadVersion.current;
    ++pipelineVersion.current;
    setBusy(true);
    setFeedbackFor(resourceKey(resource));
    setMessage(`Selecting ${resource.kind}…`);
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
    setFeedbackFor(resourceKey(repository));
    setMessage('Connecting document…');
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
    let bindingSaved = false;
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
      bindingSaved = true;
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
    } catch (error) {
      if (scopeRef.current === scope && loadVersion.current === version) {
        const rejected = !bindingSaved && selectionFailure(error);
        if (rejected) pending.current = null;
        setMessage(rejected || 'Source write outcome is unknown. Check saved bindings before retrying with the same request.');
      }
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
    setFeedbackFor(resourceKey(resource));
    setMessage('Preparing repository preview…');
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
        setMessage('Repository preview is ready below.');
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
    setFeedbackFor(null);
    setMessage('Creating repository…');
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

  const feedback = (target: string | null) => feedbackFor === target && (message || pending.current)
    ? <div ref={feedbackRef} className="product-source-feedback">
      {message && <p role="status">{message}</p>}
      {pending.current && !busy && <button type="button" onClick={() => { setMessage('Checking source selection…'); void submit(pending.current!); }}>Check source selection</button>}
    </div> : null;

  return <section aria-label="Project sources" className="blueprint-card product-card product-sources space-y-3">
    <h2 className="text-xl font-semibold">{section === 'basic' ? 'Connections' : section === 'advanced' ? 'Environments & delivery' : 'Existing Project sources'}</h2>
    <button ref={addConnectionButton} type="button" className="product-primary" onClick={() => setAddingConnection(true)}>Add connection</button>
    {addingConnection && <ProductConnectionSetup productId={productId} projectId={projectId} onSaved={onSaved}
      initialService={isConnectionService(requestedService) ? requestedService : undefined}
      onClose={() => {
        setAddingConnection(false);
        const next = new URLSearchParams(searchParams); next.delete('connection_setup'); setSearchParams(next, { replace: true });
        setJiraRevision(current => current + 1); void load();
        window.setTimeout(() => addConnectionButton.current?.focus(), 0);
      }} />}
    <h3 className="font-semibold">Existing connections</h3>
    <p>Choose a connection to add its sources to this product.</p>
    {feedback(null)}
    {coverage === 'loading' && <p role="status">Checking authorized connections…</p>}
    {coverage === 'unavailable' && <p role="alert">Sources unavailable. Retry or check your connections; Product saving remains available.</p>}
    {coverage === 'ready' && !sources.length && !nextCursor && <p>No connected sources yet. Use Add connection to connect your first service.</p>}
    {coverage === 'ready' && sources.map((source) => <div className="product-connection" key={`${source.connection_ref.kind}:${source.connection_ref.id}`}>
      <button type="button" disabled={busy || inspecting !== null} aria-busy={inspecting === connectionKey(source)} aria-expanded={selected?.connection_ref.kind === source.connection_ref.kind && selected.connection_ref.id === source.connection_ref.id}
        onClick={() => void inspect(source)}>
        <span className="product-connection-identity">
          <span className="product-provider-icon"><ProviderIcon provider={source.provider} /></span>
          <span className="product-connection-copy"><span>Inspect {source.label}</span><span className="product-provider-label">{providerLabel(source.provider)}</span></span>
        </span>
        <LineIcon className="h-4 w-4 shrink-0"><path d="m9 5 7 7-7 7" /></LineIcon>
      </button>
      {feedback(connectionKey(source))}
      {selected && connectionKey(selected) === connectionKey(source) && <div aria-label="Source coverage" className="product-source-results">
        <p className="flex items-center gap-2"><ProviderIcon provider={selected.provider} /><span>{selected.label} · {providerLabel(selected.provider)} · {selected.coverage} coverage · {selected.health}</span></p>
        {selected.coverage === 'partial' && <p>Only listed native IDs are covered. Verify other regions or add a supported adapter before selecting them.</p>}
        {(selected.coverage === 'unavailable' || selected.coverage === 'denied') && <p role="alert">Connection metadata unavailable. Verify or reconnect before selecting; Product saving remains available.</p>}
        {selected.resources?.filter(resource => accepts(resource.kind) || (section === 'advanced' && resource.kind === 'repository')).map((resource) => <div role="group" aria-label={`${resource.kind}: ${resource.name}`} className="product-source-resource" key={`${resource.kind}:${resource.namespace}:${resource.native_id}:${resource.source_revision}`}>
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
          {feedback(resourceKey(resource))}
          {pipelineSelection && pipelineSelection.repositoryId === resource.native_id && <div aria-label="Existing pipelines">
            <p>Existing pipelines for repository {pipelineSelection.repositoryId} · {pipelineSelection.source.coverage} coverage</p>
            {(pipelineSelection.source.coverage === 'denied' || pipelineSelection.source.coverage === 'unavailable') && <p role="alert">Pipeline read access unavailable; no provider configuration changed.</p>}
            {pipelineSelection.source.resources?.map((resource) => <div key={`${resource.native_id}:${resource.source_revision}`}>
              <p>pipeline: {resource.name} · {resource.native_id}</p>
              <button type="button" disabled={busy} onClick={() => void choose(pipelineSelection.source, resource)}>Select pipeline</button>
              {feedback(resourceKey(resource))}
            </div>)}
            {pipelineSelection.source.resource_cursor && <button type="button" disabled={busy} onClick={() => void morePipelines()}>More pipelines</button>}
          </div>}
        </div>)}
        {selected.resource_cursor && <button type="button" disabled={busy} onClick={() => void moreResources()}>More resources</button>}
      </div>}
    </div>)}
    {coverage === 'ready' && nextCursor && <button type="button" disabled={busy} onClick={() => void moreConnections()}>More connections</button>}
    {coverage === 'ready' && nextCursor && <p>Other connections may have additional adapters; load them to check coverage.</p>}
    {section !== 'basic' && coverage === 'ready' && !nextCursor && !hasAdapter('pipeline') && <p>Pipeline selection unavailable: connect a supported existing pipeline adapter when available. No pipeline will be created.</p>}
    {section !== 'basic' && coverage === 'ready' && !nextCursor && !hasAdapter('support') && <p>Support selection unavailable: connect a supported existing support adapter when available.</p>}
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

    <button type="button" onClick={() => void load()}>Refresh sources</button>
    {section !== 'advanced' && !addingConnection && <JiraContextSources key={`${scope}:${jiraRevision}`} productId={productId} projectId={projectId} onSaved={onSaved} />}
  </section>;
}
