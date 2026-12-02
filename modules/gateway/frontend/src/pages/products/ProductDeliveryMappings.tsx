import { useEffect, useState } from 'react';
import { Button, Modal } from '@/components/ui';
import { ProviderIcon } from '@/components/ui/ProviderIcon';
import { ProductDeliveryIcon } from './ProductDeliveryIcon';
import { discoverRepositoryEnvironments, type DeliveryComponent, type DiscoveredEnvironment, type EnvironmentSource, type SharedProductProfile, type SharedProfilePatch } from '@/services/products';

export type DeliveryMappingProps = { productId: string; profile: SharedProductProfile; disabled: boolean; onSave: (patch: SharedProfilePatch) => Promise<boolean>; message: string; retryWrite: boolean; saving: boolean; onRetry: () => Promise<boolean> };

export function ProductEnvironmentSources({ environmentId, ...props }: DeliveryMappingProps & { environmentId: string }) {
  const { productId, profile, disabled, onSave, message, retryWrite, saving, onRetry } = props;
  const [editing, setEditing] = useState<EnvironmentSource | null>(null);
  const [found, setFound] = useState<DiscoveredEnvironment[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);
  const repositoryId = editing?.repository_id;
  const repositories = profile.resources.filter(repo => repo.kind === 'repository' && ['github', 'gitlab'].includes(repo.provider));
  const targets = profile.resources.filter(row => ['environment', 'deployment_application'].includes(row.kind));
  const sources = profile.delivery?.environment_sources ?? [];
  const locked = disabled || profile.delivery?.editable === false;
  useEffect(() => {
    let active = true;
    setFound([]); setError('');
    if (!repositoryId) { setLoading(false); return; }
    setLoading(true);
    void (async () => {
      try {
        const rows: DiscoveredEnvironment[] = [];
        const pages = new Set<number>();
        let page = 1;
        do {
          if (pages.has(page) || pages.size >= 20) throw new Error('Too many pages');
          pages.add(page);
          const result = await discoverRepositoryEnvironments(productId, repositoryId, page);
          if (!active) return;
          if (result.schema_version !== 'repository-environments/1.0' || result.repository_id !== repositoryId || !Array.isArray(result.items)) throw new Error('Wrong repository');
          rows.push(...result.items);
          if (!result.next_cursor) break;
          const next = Number(result.next_cursor);
          if (next !== page + 1) throw new Error('Invalid continuation');
          page = next;
        } while (true);
        setFound(rows);
      } catch { if (active) setError('Could not load repository environments. Check access and retry. Existing mappings are preserved.'); }
      finally { if (active) setLoading(false); }
    })();
    return () => { active = false; };
  }, [productId, repositoryId, attempt]);
  async function save() {
    if (!editing) return;
    const { id, ...value } = editing;
    const discovered = found.find(row => row.native_id === editing.native_id);
    if (discovered) value.name = discovered.name;
    if (await onSave({ delivery: { environment_sources: { [id]: value } } })) setEditing(null);
  }
  const connectButton = <button type="button" className="product-text-button" disabled={locked || !repositories.length} onClick={() => setEditing({ id: crypto.randomUUID(), environment_id: environmentId, repository_id: '', native_id: '', name: '', url: '', target_resource_id: null })}>Connect repository environment</button>;
  const connected = sources.filter(source => source.environment_id === environmentId);
  const selected = found.find(row => row.native_id === editing?.native_id);
  return <div className="product-repository-environments">
    {!!connected.length && <details><summary>Repository environments ({connected.length})</summary><ul>{connected.map(source => {
      const repo = repositories.find(row => row.id === source.repository_id);
      const target = targets.find(row => row.id === source.target_resource_id);
      return <li key={source.id} className="product-delivery-pipeline"><div className="min-w-0 flex-1"><strong>{source.name}</strong><p className="product-muted product-delivery-icon-label">{repo && <><ProviderIcon provider={repo.provider} className="h-4 w-4 shrink-0" /><span>{repo.provider === 'github' ? 'GitHub' : 'GitLab'} · {repo.label}</span></>}</p>
        {target && <p className="product-muted">{target.label}</p>}
        {source.url && <a href={source.url} target="_blank" rel="noopener noreferrer" className="product-text-button">Open application</a>}
      </div><Button variant="secondary" disabled={locked} aria-label={`Edit ${repo?.label} environment ${source.name}`} onClick={() => setEditing({ ...source })}>Edit</Button></li>;
    })}</ul>{connectButton}</details>}
    {!connected.length && connectButton}
    <Modal isOpen={!!editing} onClose={() => { if (!disabled) setEditing(null); }} title="Connect repository environment" size="md">
      {editing && <form className="product-workspace space-y-4" onSubmit={event => { event.preventDefault(); void save(); }}>
        <p>Connect a repository’s environment to a shared product environment. Other repositories can use the same product environment.</p>
        <label className="block">Product environment<select className="product-profile-input" disabled={locked} value={editing.environment_id} onChange={event => setEditing({ ...editing, environment_id: event.target.value })}>{profile.environments.map(env => <option key={env.id} value={env.id}>{env.name}{env.environment_class === 'production' ? ' (Production)' : ''}</option>)}</select></label>
        <label className="block">Repository<select className="product-profile-input" required disabled={locked} value={editing.repository_id} onChange={event => setEditing({ ...editing, repository_id: event.target.value, native_id: '', name: '', url: '' })}><option value="">Choose a repository</option>{repositories.map(repo => <option key={repo.id} value={repo.id}>{repo.label} ({repo.provider})</option>)}</select></label>
        {loading && <p role="status">Discovering environments…</p>}
        {error && <p role="alert">{error} <button type="button" onClick={() => setAttempt(value => value + 1)}>Retry</button></p>}
        {!!repositoryId && !loading && !error && !found.length && <p>No environments are defined in this repository yet.</p>}
        <label className="block">Repository environment<select className="product-profile-input" required disabled={locked || loading} value={editing.native_id} onChange={event => { const row = found.find(item => item.native_id === event.target.value); if (row) setEditing({ ...editing, native_id: row.native_id, name: row.name, url: row.url }); }}><option value="">Choose an environment</option>
          {editing.native_id && !found.some(row => row.native_id === editing.native_id) && <option value={editing.native_id}>{editing.name} (saved mapping)</option>}
          {found.map(row => <option key={row.native_id} value={row.native_id}>{row.name}</option>)}
        </select></label>
        {selected?.suggested_class && <p className="product-muted">Provider tier: {selected.suggested_class}. Your product classification stays unchanged.</p>}
        <details><summary>Application URL &amp; infrastructure (optional)</summary>
          <label className="block">Application URL<input className="product-profile-input" type="url" placeholder="https://app.example.com" disabled={locked} value={editing.url} onChange={event => setEditing({ ...editing, url: event.target.value })} /></label>
          <label className="block">Infrastructure target<select className="product-profile-input" disabled={locked} value={editing.target_resource_id ?? ''} onChange={event => setEditing({ ...editing, target_resource_id: event.target.value || null })}><option value="">No target selected</option>{targets.map(target => <option key={target.id} value={target.id}>{target.label}</option>)}</select></label>
        </details>
        <div className="flex flex-wrap gap-3"><Button type="submit" disabled={locked || loading || !editing.native_id}>Save connection</Button>
          {sources.some(source => source.id === editing.id) && <Button type="button" variant="secondary" disabled={locked} onClick={async () => { if (await onSave({ delivery: { environment_sources: { [editing.id]: null } } })) setEditing(null); }}>Remove connection</Button>}
          <Button type="button" variant="secondary" disabled={disabled} onClick={() => setEditing(null)}>Cancel</Button></div>
        {message && <p role="status">{message}</p>}{retryWrite && <Button type="button" disabled={saving} onClick={async () => { if (await onRetry()) setEditing(null); }}>Check save status</Button>}
      </form>}
    </Modal>
  </div>;
}

export function ProductComponents({ profile, disabled, onSave, message, retryWrite, saving, onRetry }: DeliveryMappingProps) {
  const [editing, setEditing] = useState<DeliveryComponent | null>(null);
  const components = profile.delivery?.components ?? [];
  const repositories = profile.resources.filter(repo => repo.kind === 'repository' && ['github', 'gitlab'].includes(repo.provider));
  const locked = disabled || profile.delivery?.editable === false;
  return <details className="product-profile-more"><summary>Components {components.length ? `(${components.length})` : '(optional)'}</summary>
    <div className="product-section-heading"><p className="product-muted">Organize deployable parts such as Frontend, API or Worker. A repository can belong to more than one component.</p><Button variant="secondary" disabled={locked || !repositories.length} onClick={() => setEditing({ id: crypto.randomUUID(), name: '', repository_ids: [] })}>Add component</Button></div>
    <ul>{components.map(component => <li key={component.id} className="product-delivery-pipeline"><div className="min-w-0 flex-1"><strong className="product-delivery-icon-label"><ProductDeliveryIcon kind="component" />{component.name}</strong><p className="product-muted">{component.repository_ids.map(id => repositories.find(repo => repo.id === id)?.label).join(', ')}</p></div><Button variant="secondary" disabled={locked} aria-label={`Edit component ${component.name}`} onClick={() => setEditing({ ...component })}>Edit</Button></li>)}</ul>
    <Modal isOpen={!!editing} onClose={() => { if (!disabled) setEditing(null); }} title="Component" size="md">
      {editing && <form className="product-workspace space-y-4" onSubmit={async event => { event.preventDefault(); const { id, ...value } = editing; if (await onSave({ delivery: { components: { [id]: value } } })) setEditing(null); }}>
        <label className="block">Component name<input className="product-profile-input" required maxLength={200} disabled={locked} value={editing.name} placeholder="e.g. Frontend or Backend API" onChange={event => setEditing({ ...editing, name: event.target.value })} /></label>
        <fieldset><legend>Repositories</legend>{repositories.map(repo => <label key={repo.id} className="flex items-start gap-2"><input type="checkbox" disabled={locked} checked={editing.repository_ids.includes(repo.id)} onChange={event => setEditing({ ...editing, repository_ids: event.target.checked ? [...editing.repository_ids, repo.id] : editing.repository_ids.filter(id => id !== repo.id) })} />{repo.label}</label>)}</fieldset>
        <div className="flex flex-wrap gap-3"><Button type="submit" disabled={locked || !editing.repository_ids.length}>Save component</Button>
          {components.some(row => row.id === editing.id) && <Button type="button" variant="secondary" disabled={locked} onClick={async () => { if (await onSave({ delivery: { components: { [editing.id]: null } } })) setEditing(null); }}>Remove component</Button>}
          <Button type="button" variant="secondary" disabled={disabled} onClick={() => setEditing(null)}>Cancel</Button></div>
        {message && <p role="status">{message}</p>}{retryWrite && <Button type="button" disabled={saving} onClick={async () => { if (await onRetry()) setEditing(null); }}>Check save status</Button>}
      </form>}
    </Modal>
  </details>;
}
