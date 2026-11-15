import { useEffect, useRef, useState } from 'react';
import { Button, Input } from '@/components/ui';
import { apiClient } from '@/services/api';
import { getProduct, productReceipt } from '@/services/products';

type Props = { productId: string; projectId: string; onCreated: () => void; onBusyChange: (busy: boolean) => void };
type Attempt = { key: string; revision: number };

function failureMessage(error: unknown) {
  const code = (error as { detail?: { code?: string } })?.detail?.code;
  switch (code) {
    case 'gitlab_repository_name_taken': return 'A different repository already uses this name. Choose another name, or use Add existing repository.';
    case 'gitlab_repository_creation_not_allowed': return 'Your product team role cannot create repositories.';
    case 'gitlab_home_not_ready': return 'Your GitLab space is still being prepared. Try again shortly.';
    case 'gitlab_home_changed': return 'The product’s GitLab space or your access changed. Refresh Profile before continuing.';
    case 'stale_revision': return 'The product was updated. Try again to use the latest version.';
    case 'operation_expired': return 'This creation request has expired. Check Add existing repository for the repository before starting again.';
    default: return 'Could not finish adding the repository. Try again with the same name to safely finish this request.';
  }
}

export default function ProductGitlabCreate({ productId, projectId, onCreated, onBusyChange }: Props) {
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const active = useRef(true);
  const inFlight = useRef(false);
  useEffect(() => { active.current = true; return () => { active.current = false; }; }, []);

  const create = async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    onBusyChange(true);
    setError('');
    const storageKey = `product-gitlab-create:${productId}:${name}`;
    try {
      // Keep the same receipt across retries, modal closes and page refreshes.
      const stored = sessionStorage.getItem(storageKey);
      const attempt: Attempt = stored ? JSON.parse(stored) : { key: productReceipt(), revision: (await getProduct(productId, projectId)).revision };
      sessionStorage.setItem(storageKey, JSON.stringify(attempt));
      await apiClient.request(`/v1/products/${encodeURIComponent(productId)}/gitlab/repositories`, {
        method: 'POST', body: { name },
        headers: { 'Idempotency-Key': attempt.key, 'If-Profile-Revision': String(attempt.revision) },
      });
      sessionStorage.removeItem(storageKey);
      if (active.current) onCreated();
    } catch (reason) {
      // A stale initial revision has no provider effect and needs a fresh request.
      if ((reason as { detail?: { code?: string } })?.detail?.code === 'stale_revision') sessionStorage.removeItem(storageKey);
      if (active.current) setError(failureMessage(reason));
    } finally {
      inFlight.current = false;
      if (active.current) { setBusy(false); onBusyChange(false); }
    }
  };

  return <form className="space-y-3" aria-label="Create GitLab repository" onSubmit={event => { event.preventDefault(); void create(); }}>
    <Input id="product-gitlab-repository-name" label="Repository name" value={name} onChange={event => { setName(event.target.value); setError(''); }}
      placeholder="my-service" required maxLength={100} pattern={'[a-z0-9]([a-z0-9_\\-]*[a-z0-9])?'} disabled={busy}
      helperText="Use lowercase letters, numbers, hyphens or underscores." />
    {error && <p role="alert">{error}</p>}
    <Button type="submit" disabled={busy || !/^[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?$/.test(name)}>{busy ? 'Creating and adding…' : 'Create and add repository'}</Button>
  </form>;
}
