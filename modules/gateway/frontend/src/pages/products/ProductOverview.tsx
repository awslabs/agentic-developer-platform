import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { createScope, getProduct, linkScope, listProductScopes, listProjectBindings, listProjects, productPath, unlinkScope, updateProduct, updateProject, productReceipt, type GovernedProject, type ProductProfile } from '@/services/products';
import { useAuth } from '@/hooks/useAuth';
import ProductOnboarding from './ProductOnboarding';
import ProductSources from './ProductSources';
import ProductOrganization from './ProductOrganization';
import { productDraftKey, readProductDraft, readProjectDraft, writeProjectDraft, readBindingWrite, writeBindingWrite, serverFieldErrors, validateProductFields, writeProductDraft, type FieldErrors, type PendingProductWrite, type PendingProjectWrite, type PendingBindingWrite } from './productDraft';

type Draft = { name: string; purpose: string; users: string };

const fromProfile = (profile: ProductProfile): Draft => ({
  name: profile.product.name,
  purpose: profile.product.purpose,
  users: profile.product.intended_users.join(', '),
});

const isDirty = (draft: Draft, baseline: ProductProfile) =>
  draft.name !== baseline.product.name ||
  draft.purpose !== baseline.product.purpose ||
  draft.users !== baseline.product.intended_users.join(', ');

export default function ProductOverview() {
  const { productId, projectId } = useParams();
  const navigate = useNavigate();
  const { user } = useAuth();
  const key = productDraftKey(user?.id, user?.orgId, `${productId}:${projectId}`);
  const bindingKey = productDraftKey(user?.id, user?.orgId, `binding:${productId}`);
  const projectKey = productDraftKey(user?.id, user?.orgId, `project:${productId}:${projectId}`);
  const projectLoadedKey = useRef<string | null>(null);
  const projectNameRef = useRef('');
  const projectBaselineRef = useRef('');
  const projectRevisionRef = useRef(0);
  const currentKey = useRef(key);
  currentKey.current = key;
  const [scopes, setScopes] = useState<string[]>([]);
  const [scopeRefresh, setScopeRefresh] = useState(0);
  const [manageOpen, setManageOpen] = useState(false);
  const [organizationOpen, setOrganizationOpen] = useState(false);
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const [candidates, setCandidates] = useState<GovernedProject[]>([]);
  const [bindingId, setBindingId] = useState<string | null>(null);
  const [candidateCursor, setCandidateCursor] = useState<string | null>(null);
  const [selectedCandidate, setSelectedCandidate] = useState('');
  const [newScopeName, setNewScopeName] = useState('');
  const [managementError, setManagementError] = useState('');
  const [bindingWrite, setBindingWrite] = useState<PendingBindingWrite | null>(() => readBindingWrite(bindingKey));
  const [bindingSaving, setBindingSaving] = useState(false);
  const [projectName, setProjectName] = useState('');
  const [projectBaseline, setProjectBaseline] = useState('');
  const [projectPending, setProjectPending] = useState<PendingProjectWrite | null>(null);
  const [projectSaving, setProjectSaving] = useState(false);
  const [projectStatus, setProjectStatus] = useState('');
  const [server, setServer] = useState<ProductProfile | null>(null);
  const [loadedKey, setLoadedKey] = useState<string | null>(null);
  const serverRef = useRef<ProductProfile | null>(null);
  const [baseline, setBaseline] = useState<ProductProfile | null>(null);
  const baselineRef = useRef<ProductProfile | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const draftRef = useRef<Draft | null>(null);
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');
  const [saving, setSaving] = useState(false);
  const [errors, setErrors] = useState<FieldErrors>({});
  const [pending, setPending] = useState<PendingProductWrite | null>(() => readProductDraft(key)?.pending ?? null);

  useEffect(() => {
    if (saving || pending) return;
    const field = (['name', 'purpose', 'users'] as const).find((field) => errors[field]);
    if (field) document.getElementById(`product-edit-${field}`)?.focus();
  }, [errors, pending, saving]);

  const changeDraft = (next: Draft) => {
    draftRef.current = next;
    setDraft(next);
    writeProductDraft(key, baselineRef.current && isDirty(next, baselineRef.current) ? next : null, baselineRef.current ?? undefined, pending ?? undefined);
    setErrors({});
    setStatus('');
  };

  const refresh = useCallback(async () => {
    if (!productId || !projectId) return;
    try {
      const latest = await getProduct(productId, projectId);
      if (currentKey.current !== key) return;
      if (serverRef.current && latest.revision < serverRef.current.revision) return;
      if (!baselineRef.current) {
        const restored = readProductDraft(key);
        if (restored?.baseline?.product_id === latest.product_id && restored.baseline.project_id === latest.project_id && isDirty(restored.fields, restored.baseline)) {
          baselineRef.current = restored.baseline;
          setBaseline(restored.baseline);
          draftRef.current = restored.fields;
          setDraft(restored.fields);
          setPending(restored.pending ?? null);
        }
      }
      const clean = !baselineRef.current || !draftRef.current || !isDirty(draftRef.current, baselineRef.current);
      if (latest.project && projectLoadedKey.current !== projectKey) {
        const restored = readProjectDraft(projectKey);
        projectNameRef.current = restored?.name ?? latest.project.name;
        projectBaselineRef.current = restored?.baseline ?? latest.project.name;
        projectRevisionRef.current = restored?.revision ?? latest.revision;
        setProjectName(projectNameRef.current);
        setProjectBaseline(projectBaselineRef.current);
        setProjectPending(restored?.pending ?? null);
        projectLoadedKey.current = projectKey;
      } else if (latest.project && projectNameRef.current === projectBaselineRef.current) {
        projectNameRef.current = latest.project.name;
        projectBaselineRef.current = latest.project.name;
        projectRevisionRef.current = latest.revision;
        setProjectName(latest.project.name);
        setProjectBaseline(latest.project.name);
      }
      serverRef.current = latest;
      setServer(latest);
      setLoadedKey(key);
      if (clean) {
        baselineRef.current = latest;
        setBaseline(latest);
        draftRef.current = fromProfile(latest);
        setDraft(draftRef.current);
      }
      setError('');
    } catch {
      if (currentKey.current !== key) return;
      setError(serverRef.current ? 'Could not refresh the latest saved information.' : 'Product unavailable or you do not have access.');
    }
  }, [productId, projectId, key, projectKey]);

  useEffect(() => {
    setScopes([]);
    if (!productId) return;
    let active = true;
    const load = async () => {
      try {
        const visible = await listProductScopes(productId);
        if (active) setScopes(visible);
      } catch {
        if (active) setScopes([]);
      }
    };
    void load();
    return () => { active = false; };
  }, [productId, projectId, scopeRefresh]);

  useEffect(() => { setBindingWrite(readBindingWrite(bindingKey)); }, [bindingKey]);

  const isOwner = !!(server && user && server.product.owner_ref.id === user.id);

  const loadCandidates = useCallback(async (cursor?: string) => {
    try {
      const page = await listProjects(cursor);
      setCandidates((previous) => cursor ? [...previous, ...page.items] : page.items);
      setCandidateCursor(page.next_cursor);
      setManagementError('');
    } catch {
      setManagementError('Could not load eligible Projects. Try again.');
    }
  }, []);

  useEffect(() => {
    if (manageOpen && isOwner) void loadCandidates();
  }, [manageOpen, isOwner, loadCandidates, scopeRefresh]);

  useEffect(() => {
    setBindingId(null);
    if (!manageOpen || !isOwner || !productId || !projectId) return;
    let active = true;
    void listProjectBindings(productId, projectId).then((history) => {
      const versions = history.items.flatMap((item) => item.relationship_versions).filter((version) => 'to_ref' in version
        ? version.to_ref.record_type === 'project' && version.to_ref.record_id === projectId && version.to_ref.project_id === projectId
        : version.project_id === projectId);
      const current = versions[versions.length - 1];
      if (active && current && !current.valid_to) setBindingId('relationship_id' in current ? current.relationship_id : current.binding_id);
    }).catch(() => { if (active) setBindingId(null); });
    return () => { active = false; };
  }, [manageOpen, isOwner, productId, projectId, scopeRefresh]);

  useEffect(() => {
    serverRef.current = null;
    baselineRef.current = null;
    draftRef.current = null;
    setServer(null);
    projectLoadedKey.current = null;
    projectNameRef.current = '';
    projectBaselineRef.current = '';
    projectRevisionRef.current = 0;
    setProjectName('');
    setProjectBaseline('');
    setProjectPending(null);
    setProjectStatus('');
    setBaseline(null);
    setDraft(null);
    setLoadedKey(null);
    setPending(readProductDraft(key)?.pending ?? null);
    void refresh();
    const interval = window.setInterval(() => { void refresh(); }, 15_000);
    window.addEventListener('focus', refresh);
    return () => { window.clearInterval(interval); window.removeEventListener('focus', refresh); };
  }, [refresh, key]);

  async function saveProject(write: PendingProjectWrite) {
    if (!productId || !projectId || projectSaving) return;
    setProjectSaving(true);
    setProjectStatus('');
    try {
      const saved = await updateProject(productId, projectId, write.revision, write.name.trim(), write.receipt);
      const latest = await getProduct(productId, projectId);
      if (latest.revision < saved.revision || currentKey.current !== key) throw new Error('Project readback unavailable.');
      serverRef.current = latest;
      setServer(latest);
      if (latest.project?.name === write.name.trim()) {
        projectNameRef.current = latest.project.name;
        projectBaselineRef.current = latest.project.name;
        projectRevisionRef.current = latest.revision;
        setProjectName(latest.project.name);
        setProjectBaseline(latest.project.name);
        setProjectPending(null);
        writeProjectDraft(projectKey, null);
        setProjectStatus('Project saved.');
      } else {
        setProjectStatus('Another edit followed yours. Review the latest Project.');
      }
    } catch (failure) {
      if ((failure as { status?: number }).status === 412) {
        setProjectPending(null);
        writeProjectDraft(projectKey, { name: projectNameRef.current, baseline: projectBaselineRef.current, revision: projectRevisionRef.current });
        setProjectStatus('Project changed elsewhere. Review the latest revision before saving.');
        await refresh();
      } else {
        setProjectStatus("Couldn't confirm the Project save. Your draft and receipt are retained; check status before retrying.");
      }
    } finally {
      setProjectSaving(false);
    }
  }

  async function applyBinding(write: NonNullable<typeof bindingWrite>) {
    if (!productId || bindingSaving) return;
    setBindingSaving(true);
    setManagementError('');
    try {
      const changed = write.kind === 'create'
        ? await createScope(productId, write.revision, write.value, write.receipt)
        : write.kind === 'link'
          ? await linkScope(productId, write.revision, write.value, write.receipt)
          : await unlinkScope(productId, write.revision, write.value, write.receipt);
      const latest = await getProduct(productId, changed.project_id);
      if (latest.revision < changed.revision || currentKey.current !== key) throw new Error('Binding readback unavailable.');
      setBindingWrite(null);
      writeBindingWrite(bindingKey, null);
      setNewScopeName('');
      setSelectedCandidate('');
      setScopeRefresh((revision) => revision + 1);
      navigate(productPath(productId, latest.project_id));
    } catch (failure) {
      if ((failure as { status?: number }).status === 412) {
        setBindingWrite(null);
        writeBindingWrite(bindingKey, null);
        setManagementError('Product changed elsewhere. Review its latest revision before trying again.');
        await refresh();
      } else if ((failure as { status?: number }).status === 409 || (failure as { status?: number }).status === 404) {
        setBindingWrite(null);
        writeBindingWrite(bindingKey, null);
        setManagementError('This Project cannot be changed here. Refresh your authorized Projects or contact an administrator.');
        await loadCandidates();
      } else {
        setManagementError("Couldn't confirm the binding change. Check status using the same receipt before retrying.");
      }
    } finally {
      setBindingSaving(false);
    }
  }

  const projectConflict = !!(server?.project && projectName !== projectBaseline && server.revision !== projectRevisionRef.current);
  const conflict = !!(loadedKey === key && server && baseline && draft && isDirty(draft, baseline) && server.revision !== baseline.revision);

  async function reconcile(write: PendingProductWrite) {
    if (saving || !productId || !projectId || !draft) return;
    setSaving(true);
    setStatus('');
    try {
      const saved = await updateProduct(productId, projectId, write.revision!, {
        name: write.fields.name.trim(),
        purpose: write.fields.purpose.trim(),
        intended_users: write.fields.users.split(',').map((user) => user.trim()),
      }, write.receipt);
      const latest = await getProduct(productId, projectId);
      if (latest.revision < saved.revision) throw new Error('Readback is older than the receipt.');
      serverRef.current = latest;
      setServer(latest);
      setLoadedKey(key);
      setPending(null);
      setError('');
      if (latest.revision === saved.revision) {
        baselineRef.current = latest;
        setBaseline(latest);
        changeDraft(fromProfile(latest));
        writeProductDraft(key, null);
        setStatus(`Saved revision ${saved.revision}`);
      } else {
        setStatus('Original edit confirmed, but another client saved newer changes. Review them before continuing.');
        writeProductDraft(key, write.fields, baselineRef.current ?? undefined);
      }
    } catch (failure) {
      if ((failure as { status?: number }).status === 412) {
        setPending(null);
        writeProductDraft(key, draft, baselineRef.current ?? undefined);
        setStatus('Your edits were not saved. Review the latest saved version before retrying.');
        await refresh();
      } else {
        const invalid = serverFieldErrors(failure);
        if (Object.keys(invalid).length) {
          setPending(null);
          writeProductDraft(key, draft, baselineRef.current ?? undefined);
          setErrors(invalid);
        }
        setStatus(Object.keys(invalid).length
          ? 'Check the highlighted fields. Your edits are still here.'
          : "We couldn't confirm the changes. Your details are kept here. When you're online, check save status.");
      }
    } finally {
      setSaving(false);
    }
  }

  function save(event: FormEvent, review = false) {
    event.preventDefault();
    if (loadedKey !== key || !draft || !server || !baseline || !productId || !projectId || saving || pending || (conflict && !review)) return;
    const invalid = validateProductFields(draft);
    if (Object.keys(invalid).length) {
      setErrors(invalid);
      setStatus('Check the highlighted fields. Your edits are still here.');
      return;
    }
    const write = { receipt: productReceipt(), fields: { ...draft }, revision: review ? server.revision : baseline.revision };
    setPending(write);
    writeProductDraft(key, draft, baseline, write);
    void reconcile(write);
  }

  return <main className="mx-auto max-w-4xl min-w-0 space-y-6 p-4 sm:p-8">
    <Link className="underline" to="/products">All products</Link>
    {error && <p role="alert">{error}</p>}
    {(!server || loadedKey !== key) && !error && <p role="status">Loading product…</p>}
    {server && draft && loadedKey === key && <>
      <h1 className="text-2xl font-bold break-words">{server.product.name}</h1>
      <p>Saved revision {server.revision}</p>
      {server.peer_availability && <section aria-label="Context and Services" className="space-y-2 rounded-lg border p-4">
        <h2 className="text-xl font-semibold">Context and Services</h2>
        {(['context', 'l5'] as const).map((peer) => <div key={peer}>
          <h3 className="font-medium">{peer === 'context' ? 'Product Context' : 'L5 services'}: {server.peer_availability![peer].status}</h3>
          <p>{server.peer_availability![peer].message}</p>
        </div>)}
      </section>}
      {productId && projectId && <details onToggle={(event) => setOrganizationOpen(event.currentTarget.open)}>
        <summary>Organization and Portfolios</summary>
        {organizationOpen && <ProductOrganization key={`${productId}:${projectId}`} productId={productId} projectId={projectId} profile={server} />}
      </details>}
      {productId && projectId && <details onToggle={(event) => setSourcesOpen(event.currentTarget.open)}>
        <summary>Project sources</summary>
        {sourcesOpen && <ProductSources key={`${productId}:${projectId}`} productId={productId} projectId={projectId} onSaved={() => void refresh()} />}
      </details>}
      {productId && projectId && user?.id && user?.orgId && <ProductOnboarding productId={productId} projectId={projectId} revision={server.revision} userId={user.id} orgId={user.orgId} />}
      {scopes.length > 1 && <label className="block">Delivery scope
        <select className="mt-1 block w-full rounded border p-2" value={projectId} disabled={projectSaving || saving || !!pending} onChange={(event) => {
          if (productId && scopes.includes(event.target.value)) navigate(productPath(productId, event.target.value));
        }}>
          {scopes.map((scope) => <option key={scope} value={scope}>{scope}</option>)}
        </select>
      </label>}
      {server.project && projectLoadedKey.current === projectKey && <section aria-label="Project configuration" className="space-y-3 rounded-lg border p-4">
        <h2 className="text-xl font-semibold">Project configuration</h2>
        <form className="space-y-3" onSubmit={(event) => {
          event.preventDefault();
          if (!projectName.trim() || projectName.trim().length > 200 || projectPending || projectSaving || projectConflict || projectName === projectBaseline) return;
          const write = { name: projectName, revision: server.revision, receipt: productReceipt() };
          setProjectPending(write);
          writeProjectDraft(projectKey, { name: projectName, baseline: projectBaseline, revision: projectRevisionRef.current, pending: write });
          void saveProject(write);
        }}>
          <label className="block">Project name<input className="mt-1 block w-full rounded border p-2" value={projectName} maxLength={200}
            disabled={!!projectPending || projectSaving} onChange={(event) => {
              projectNameRef.current = event.target.value;
              setProjectName(event.target.value);
              writeProjectDraft(projectKey, event.target.value !== projectBaseline
                ? { name: event.target.value, baseline: projectBaseline, revision: projectRevisionRef.current } : null);
            }} /></label>
          {projectConflict && <div role="alert">Project changed elsewhere. Your draft is retained.
            <button type="button" className="ml-2 underline" onClick={() => {
              projectBaselineRef.current = server.project!.name;
              projectRevisionRef.current = server.revision;
              setProjectBaseline(server.project!.name);
              writeProjectDraft(projectKey, { name: projectName, baseline: server.project!.name, revision: server.revision });
            }}>Review latest Project before saving my draft</button>
          </div>}
          {projectStatus && <p role="status">{projectStatus}</p>}
          {projectPending && <button type="button" className="underline" disabled={projectSaving} onClick={() => void saveProject(projectPending)}>Check Project save status</button>}
          <button className="rounded bg-primary-600 px-4 py-2 text-white disabled:opacity-50" disabled={projectSaving || !!projectPending || projectConflict || projectName === projectBaseline || !projectName.trim()}>Save Project</button>
        </form>
      </section>}
      <details onToggle={(event) => setManageOpen(event.currentTarget.open)}>
        <summary>More options</summary>
        <section className="space-y-3 p-3" aria-label="Manage delivery scopes">
          <h2 className="font-semibold">Manage delivery scopes</h2>
          {isOwner && bindingId && <p>Binding ID: {bindingId}</p>}
          <p>Team mapping is managed in <Link className="underline" to="/admin/organizations">Organization administration (administrator access required)</Link>.</p>
          {!isOwner ? <p>Ask your organization administrator for team access and the Product owner to manage delivery scopes. You can still edit permitted Product information.</p> : <>
            <form onSubmit={(event) => {
              event.preventDefault();
              if (!productId || !newScopeName.trim() || newScopeName.trim().length > 200 || bindingWrite) return;
              const write = { kind: 'create' as const, value: newScopeName.trim(), revision: server.revision, receipt: productReceipt() };
              setBindingWrite(write);
              writeBindingWrite(bindingKey, write);
              void applyBinding(write);
            }}>
              <label className="block">New Project name<input className="mt-1 rounded border p-2" value={newScopeName} maxLength={200}
                onChange={(event) => setNewScopeName(event.target.value)} /></label>
              <button className="underline" disabled={bindingSaving || !!bindingWrite || !newScopeName.trim()}>Add delivery scope</button>
            </form>
            <form onSubmit={(event) => {
              event.preventDefault();
              if (!selectedCandidate || bindingWrite) return;
              const write = { kind: 'link' as const, value: selectedCandidate, revision: server.revision, receipt: productReceipt() };
              setBindingWrite(write);
              writeBindingWrite(bindingKey, write);
              void applyBinding(write);
            }}>
              <label className="block">Existing Project<select className="ml-2 rounded border p-2" value={selectedCandidate}
                onChange={(event) => setSelectedCandidate(event.target.value)}>
                <option value="">Select an eligible Project</option>
                {candidates.filter((candidate) => candidate.product_id === null).map((candidate) =>
                  <option key={candidate.id} value={candidate.id}>{candidate.name}</option>)}
              </select></label>
              <button className="underline" disabled={bindingSaving || !!bindingWrite || !selectedCandidate}>Link Project</button>
            </form>
            {candidateCursor && <button type="button" className="underline" onClick={() => void loadCandidates(candidateCursor)}>Load more Projects</button>}
            {scopes.length > 1 && <button type="button" className="underline" disabled={bindingSaving || !!bindingWrite}
              onClick={() => {
                if (!projectId || !window.confirm('Unlink this Project? Saved configuration and assets will be kept.')) return;
                const write = { kind: 'unlink' as const, value: projectId, revision: server.revision, receipt: productReceipt() };
                setBindingWrite(write);
                writeBindingWrite(bindingKey, write);
                void applyBinding(write);
              }}>Unlink this Project</button>}
            {bindingWrite && !bindingSaving && <button type="button" className="underline" onClick={() => void applyBinding(bindingWrite)}>Check binding status</button>}
            {managementError && <p role="alert">{managementError}</p>}
          </>}
        </section>
      </details>
      <section aria-label="Information" className="space-y-3 rounded-lg border p-4">
        <h2 className="text-xl font-semibold">Information</h2>
        <p className="break-words"><strong>Purpose:</strong> {server.product.purpose}</p>
        <p className="break-words"><strong>Intended users:</strong> {server.product.intended_users.join(', ')}</p>
      </section>
      <form noValidate className="space-y-4 rounded-lg border p-4" onSubmit={(event) => void save(event)}>
        <h2 className="text-xl font-semibold">Edit information</h2>
        <label className="block">Name<input id="product-edit-name" className="mt-1 block w-full rounded border p-2" value={draft.name} disabled={saving || !!pending} aria-invalid={!!errors.name} aria-describedby={errors.name ? "product-edit-name-error" : undefined} maxLength={200} onChange={(event) => changeDraft({ ...draft, name: event.target.value })} /></label>
        {errors.name && <p id="product-edit-name-error">{errors.name}</p>}
        <label className="block">Purpose<textarea id="product-edit-purpose" className="mt-1 block w-full rounded border p-2" value={draft.purpose} disabled={saving || !!pending} aria-invalid={!!errors.purpose} aria-describedby={errors.purpose ? "product-edit-purpose-error" : undefined} maxLength={10000} onChange={(event) => changeDraft({ ...draft, purpose: event.target.value })} /></label>
        {errors.purpose && <p id="product-edit-purpose-error">{errors.purpose}</p>}
        <label className="block">Intended users<input id="product-edit-users" className="mt-1 block w-full rounded border p-2" value={draft.users} disabled={saving || !!pending} aria-invalid={!!errors.users} aria-describedby={errors.users ? "product-edit-users-error" : undefined} onChange={(event) => changeDraft({ ...draft, users: event.target.value })} /></label>
        {errors.users && <p id="product-edit-users-error">{errors.users}</p>}
        {conflict && <div role="alert" className="space-y-2 rounded border p-3">
          <h3 className="font-semibold">Review conflicting changes</h3>
          <p>Another client saved revision {server.revision}. Your unsaved edits are still in the fields above.</p>
          <p>Latest saved: {server.product.name}; {server.product.purpose}; {server.product.intended_users.join(', ')}</p>
          <button type="button" className="mr-4 underline" disabled={saving || !!pending} onClick={() => {
            baselineRef.current = server;
            setBaseline(server);
            changeDraft(fromProfile(server));
          }}>Use latest saved values</button>
          <button type="button" className="underline" disabled={saving || !!pending} onClick={(event) => void save(event, true)}>Replace saved fields with my edits</button>
        </div>}
        {status && <p role="status">{status}</p>}
        {pending && <button type="button" className="underline" disabled={saving} onClick={() => void reconcile(pending)}>Check save status</button>}
        <button className="rounded bg-primary-600 px-4 py-2 text-white disabled:opacity-50" disabled={saving || !!pending || !baseline || !isDirty(draft, baseline) || conflict}>Save changes</button>
      </form>
      <p>Onboarding, configuration and resources are not yet enabled for this product.</p>
    </>}
  </main>;
}
