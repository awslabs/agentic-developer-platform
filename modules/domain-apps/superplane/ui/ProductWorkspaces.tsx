import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Button } from '@/components/ui';
import { useAuth } from '@/hooks/useAuth';
import { getAccessToken } from '@/services/auth';
import { createManagementWorkspace, listWorkspaces, ScopeGuard, type ManagementWorkspaceRequest } from './client';
import type { WorkspaceSummary } from './contract';

/** Product context supplies ownership; the API checks access for every operation. */
export function ProductWorkspaces({ productId, projectId }: { productId: string; projectId: string }) {
  const { user } = useAuth();
  const token = getAccessToken();
  const identity = `${user?.orgId}:${user?.id}:${productId}:${projectId}:${token}`;
  return <WorkspaceList key={identity} productId={productId} projectId={projectId} />;
}

function WorkspaceList({ productId, projectId }: { productId: string; projectId: string }) {
  const guard = useMemo(() => new ScopeGuard(), []);
  const request = useRef<ManagementWorkspaceRequest | null>(null);
  const [workspaces, setWorkspaces] = useState<WorkspaceSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [createError, setCreateError] = useState('');
  const [notice, setNotice] = useState('');
  const [name, setName] = useState('');
  const [creating, setCreating] = useState(false);
  const [showCreate, setShowCreate] = useState(false);

  const refresh = useCallback(async () => {
    setLoading(true);
    setLoadError('');
    const result = await listWorkspaces(guard, { product_id: productId, project_id: projectId });
    if (!result.ok && 'superseded' in result) return;
    setLoading(false);
    if (result.ok) setWorkspaces(result.value.workspaces);
    else if ('unavailable' in result) {
      setWorkspaces([]);
      setLoadError(result.unavailable.detail);
    }
  }, [guard, productId, projectId]);

  useEffect(() => {
    void refresh();
    return () => guard.supersede();
  }, [guard, refresh]);

  useEffect(() => {
    if (loading || !workspaces.some(workspace => workspace.status === 'registering')) return;
    const timer = window.setTimeout(() => void refresh(), 5000);
    return () => window.clearTimeout(timer);
  }, [loading, refresh, workspaces]);

  async function create(event: FormEvent) {
    event.preventDefault();
    if (creating || !name.trim()) return;
    // Keep the original identity after an uncertain response; retry is not a new create.
    request.current ??= { operation_id: crypto.randomUUID(), name: name.trim(), product_id: productId, project_id: projectId, placement: 'management' };
    setCreating(true);
    setCreateError('');
    setNotice('');
    const result = await createManagementWorkspace(guard, request.current);
    if (!result.ok && 'superseded' in result) return;
    setCreating(false);
    if (!result.ok) {
      if ('unavailable' in result) setCreateError(result.unavailable.detail);
      return;
    }
    request.current = null;
    setName('');
    setShowCreate(false);
    setNotice(result.value.status === 'registering' ? 'Workspace creation started.' : `Workspace registered. Status: ${result.value.status}.`);
    await refresh();
  }

  return <section className="blueprint-card product-card space-y-4" aria-label="AI Superplane">
    <div className="product-section-heading">
      <div><h2>AI Superplane</h2><p className="product-muted">Workspaces for this Product and project.</p></div>
      <div className="flex gap-2"><Button variant="secondary" disabled={loading || creating} onClick={() => void refresh()}>Refresh</Button>
        <Button disabled={loading || Boolean(loadError) || creating} onClick={() => setShowCreate(true)}>Create workspace</Button></div>
    </div>
    <p>Each workspace on the management cluster has its own namespace. You can create more than one workspace.</p>
    {notice && <p role="status">{notice}</p>}
    {loading && <p role="status">Loading workspaces…</p>}
    {loadError && <p role="alert">{loadError} <button type="button" className="underline" onClick={() => void refresh()}>Retry</button></p>}
    {!loading && !loadError && workspaces.length === 0 && <p>No workspaces yet.</p>}
    {workspaces.length > 0 && <table className="w-full text-left">
      <caption className="sr-only">Product workspaces</caption>
      <thead><tr><th>Name</th><th>Isolation</th><th>Status</th></tr></thead>
      <tbody>{workspaces.map(workspace => <tr key={workspace.id}>
        <td>{workspace.name}</td><td>{workspace.isolation_mode || 'Not reported'}</td><td>{workspace.status}</td>
      </tr>)}</tbody>
    </table>}
    {showCreate && <form className="space-y-3" onSubmit={event => void create(event)}>
      <h3>Create workspace</h3>
      <p className="product-muted">Use a namespace in the ADP management cluster.</p>
      <label className="block">Workspace name<input className="mt-1 block w-full rounded border p-2" required maxLength={255} value={name}
        disabled={creating || request.current !== null} onChange={event => setName(event.target.value)} /></label>
      {createError && <p role="alert">{createError} Retrying uses the same workspace request.</p>}
      <Button type="submit" disabled={creating || !name.trim()}>{creating ? 'Creating workspace…' : request.current ? 'Retry creation' : 'Create'}</Button>
      {!request.current && <Button type="button" variant="secondary" onClick={() => setShowCreate(false)}>Cancel</Button>}
    </form>}
    <a className="product-action-link" href="/superplane">Open existing Superplane workspace tools</a>
  </section>;
}
