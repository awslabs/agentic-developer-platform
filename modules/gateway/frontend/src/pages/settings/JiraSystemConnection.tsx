import { useEffect, useState } from 'react';
import { listProducts, type ProductSummary } from '@/services/products';
import { disconnectJiraSystemConnection, verifyJiraSystemConnection, listJiraSystemConnections, saveJiraSystemConnection, type JiraSystemConnection as Connection } from '@/services/jiraContext';

export default function JiraSystemConnection() {
  const [connections, setConnections] = useState<Connection[]>([]);
  const [products, setProducts] = useState<ProductSummary[]>([]);
  const [selected, setSelected] = useState<Connection | null>(null);
  const [editing, setEditing] = useState(false);
  const [label, setLabel] = useState('Shared Jira');
  const [site, setSite] = useState('');
  const [key, setKey] = useState('');
  const [expiry, setExpiry] = useState('');
  const [allowed, setAllowed] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [ready, setReady] = useState(false);

  async function reload() {
    const page = await listJiraSystemConnections();
    setConnections(page.connections);
    setReady(true);
  }
  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const page = await listJiraSystemConnections();
        const choices: ProductSummary[] = [];
        let cursor: string | undefined;
        do {
          const products = await listProducts(cursor);
          choices.push(...products.items);
          cursor = products.next_cursor ?? undefined;
        } while (cursor && active);
        if (active) { setConnections(page.connections); setProducts(choices); setReady(true); }
      } catch { if (active) setMessage('Shared Jira setup is unavailable in this deployment.'); }
    })();
    return () => { active = false; };
  }, []);

  function edit(connection: Connection | null) {
    setSelected(connection); setEditing(true); setKey(''); setMessage('');
    setLabel(connection?.label ?? 'Shared Jira'); setSite(connection?.site_id ?? '');
    setAllowed(connection?.product_ids ?? []); setExpiry('');
  }
  async function save(event: React.FormEvent) {
    event.preventDefault(); setBusy(true); setMessage('');
    const apiKey = key;
    setKey('');
    try {
      await saveJiraSystemConnection({ label, site_id: site.trim(), api_key: apiKey,
        expires_at: new Date(`${expiry}T00:00:00Z`).toISOString(), product_ids: allowed,
        ...(selected ? { expected_revision: selected.revision } : {}),
      }, selected?.id);
      setEditing(false); setSelected(null);
      setMessage('Shared Jira connection verified. Choose its Jira projects in Product connections.');
    } catch {
      setEditing(false); setSelected(null);
      setMessage('Could not verify the connection. Check the service account token, site ID, expiry and Atlassian MCP permissions. Refresh before retrying.');
    } finally {
      try { await reload(); } catch { setReady(false); }
      setBusy(false);
    }
  }
  async function verify(connection: Connection) {
    setBusy(true); setMessage('');
    try { await verifyJiraSystemConnection(connection.id); await reload(); setMessage('Shared Jira identity and current tools verified.'); }
    catch { setMessage('Verification failed. Check the service account’s Jira access and token expiry before replacing it.'); }
    finally { setBusy(false); }
  }
  async function disconnect(connection: Connection) {
    setBusy(true); setMessage('');
    try {
      const result = await disconnectJiraSystemConnection(connection.id);
      await reload();
      setMessage(result.provider_cleanup_pending ? 'Access revoked. Credential cleanup is pending; use Retry cleanup.' : 'Shared Jira access revoked.');
    } catch { setMessage('Could not confirm revocation. Refresh status before retrying.'); }
    finally { setBusy(false); }
  }
  return <details className="mt-4 border-t pt-3">
    <summary className="cursor-pointer font-medium">Shared Jira access for Products</summary>
    <p className="mt-2 text-sm">Use an Atlassian service account so Product members and their agents can read Jira without personal Jira connections.</p>
    {message && <p aria-live="polite" className="mt-2 text-sm">{message}</p>}
    {connections.map(connection => <div className="mt-3 rounded border p-3" key={connection.id}>
      <p>{connection.label} · {new Date(connection.expires_at) <= new Date() && connection.status === 'ready' ? 'expired' : connection.status}</p>
      <p className="text-sm">Expires {new Date(connection.expires_at).toLocaleDateString()} · {connection.product_ids.length} Products</p>
      {connection.status === 'ready' && <button type="button" disabled={busy} className="mr-3 underline" onClick={() => void verify(connection)}>Verify again</button>}
      <button type="button" disabled={busy} className="mr-3 underline" onClick={() => edit(connection)}>Replace token or change access</button>
      <button type="button" disabled={busy} className="underline" onClick={() => void disconnect(connection)}>{connection.status === 'revoked' ? 'Retry cleanup' : 'Revoke shared access'}</button>
    </div>)}
    {ready && !editing && <button type="button" disabled={busy} className="mt-3 rounded border px-3 py-1" onClick={() => edit(null)}>Set up shared Jira</button>}
    {editing && <form onSubmit={save} className="mt-3 space-y-3">
      <p className="text-sm">An Atlassian organization admin must enable API token access to Rovo MCP and create a scoped service account token. <a className="underline" href="https://developer.atlassian.com/cloud/rovo-mcp/guides/configuring-authentication-via-api-token/" target="_blank" rel="noreferrer">Atlassian setup guide</a></p>
      <label className="block">Connection name<input required maxLength={200} value={label} onChange={e => setLabel(e.target.value)} className="ml-2 rounded border p-1 dark:bg-gray-900" /></label>
      <label className="block">Jira site ID<input required readOnly={!!selected} placeholder="Cloud ID (UUID)" value={site} onChange={e => setSite(e.target.value)} className="ml-2 rounded border p-1 dark:bg-gray-900" /></label>
      <label className="block">Service account token<input required type="password" autoComplete="off" value={key} onChange={e => setKey(e.target.value)} className="ml-2 rounded border p-1 dark:bg-gray-900" /></label>
      <p className="text-sm">The token is stored in AgentCore Identity. ADP does not display it again. Replace it here before it expires.</p>
      <label className="block">Token expiry date (UTC)<input required type="date" value={expiry} onChange={e => setExpiry(e.target.value)} className="ml-2 rounded border p-1 dark:bg-gray-900" /></label>
      <fieldset><legend>Products allowed to use this connection</legend>
        <p className="text-sm">Members of these Products can select any Jira project or board this account can read. Limit the service account’s Jira permissions to the information you intend to share.</p>
        {products.map(product => <label className="block" key={product.id}><input type="checkbox" checked={allowed.includes(product.id)} onChange={e => setAllowed(current => e.target.checked ? [...current, product.id] : current.filter(id => id !== product.id))} /> {product.name}</label>)}
        {!products.length && <p>Create a Product before setting up shared Jira.</p>}
      </fieldset>
      <button disabled={busy || !allowed.length} className="rounded border px-3 py-1" type="submit">{busy ? 'Verifying…' : 'Verify and save'}</button>
      <button disabled={busy} type="button" className="ml-3 underline" onClick={() => { setEditing(false); setKey(''); }}>Cancel</button>
    </form>}
  </details>;
}
