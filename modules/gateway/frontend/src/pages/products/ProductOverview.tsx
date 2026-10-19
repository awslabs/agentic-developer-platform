import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { Link, useParams } from 'react-router-dom';
import { getProduct, updateProduct, productReceipt, type ProductProfile } from '@/services/products';
import { useAuth } from '@/hooks/useAuth';
import { productDraftKey, readProductDraft, serverFieldErrors, validateProductFields, writeProductDraft, type FieldErrors, type PendingProductWrite } from './productDraft';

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
  const { user } = useAuth();
  const key = productDraftKey(user?.id, user?.orgId, `${productId}:${projectId}`);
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
      setError(serverRef.current ? 'Could not refresh the latest saved information.' : 'Product unavailable or you do not have access.');
    }
  }, [productId, projectId, key]);

  useEffect(() => {
    serverRef.current = null;
    baselineRef.current = null;
    draftRef.current = null;
    setServer(null);
    setBaseline(null);
    setDraft(null);
    setLoadedKey(null);
    setPending(readProductDraft(key)?.pending ?? null);
    void refresh();
    const interval = window.setInterval(() => { void refresh(); }, 15_000);
    window.addEventListener('focus', refresh);
    return () => { window.clearInterval(interval); window.removeEventListener('focus', refresh); };
  }, [refresh, key]);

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
      <details><summary>More options</summary><p>Manage delivery scopes — not yet enabled.</p></details>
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
