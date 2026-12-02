import { useEffect, useState } from 'react';
import { Button } from '@/components/ui';
import { ProviderIcon } from '@/components/ui/ProviderIcon';
import { listProductAws, setProductAwsAgentAccess, disconnectProductAws, type ProductAwsConnection } from '@/services/productAws';

export default function ProductAwsAccess({ productId, projectId, revision }: { productId: string; projectId: string; revision: number }) {
  const [accounts, setAccounts] = useState<ProductAwsConnection[]>([]);
  const [cli, setCli] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    listProductAws(productId).then(items => { if (active) { setAccounts(items); setError(''); } }).catch(() => { if (active) setError('Shared AWS access could not be loaded.'); });
    return () => { active = false; };
  }, [productId, revision]);
  async function update(account: ProductAwsConnection, disconnect = false) {
    setBusy(true); setError('');
    try {
      if (disconnect) await disconnectProductAws(productId, account.id);
      else await setProductAwsAgentAccess(productId, account.id, !account.agent_consent);
      setAccounts(await listProductAws(productId));
    } catch { setError('Could not update AWS access. Check your product permissions and try again.'); }
    finally { setBusy(false); }
  }
  return <div className="space-y-2">
    {error && <p role="alert">{error}</p>}
    {accounts.filter(account => !account.expires_at).map(account => <div key={account.id}>
      <div className="product-profile-resource"><ProviderIcon provider="aws" /><div className="min-w-0 flex-1">
        {account.scopes?.purpose === 'superplane' && <p className="product-muted">Superplane · {account.scopes.superplane_cluster_name} · {account.scopes.superplane_region}</p>}
        <strong>{account.label}</strong><p className="product-muted">{account.scopes?.status === 'verified' ? 'Connected' : 'Setup required'} · Shared with product team{account.agent_consent ? ' and agents' : ''}</p>
      </div>
        <Button variant="secondary" disabled={account.scopes?.status !== 'verified'} onClick={() => setCli(cli === account.id ? null : account.id)}>Use with AWS CLI</Button>
        {account.can_manage && <details><summary>Manage access</summary>
          <Button variant="secondary" disabled={busy} onClick={() => void update(account)}>{account.agent_consent ? 'Turn off agent access' : 'Allow agent access'}</Button>
          <Button variant="secondary" disabled={busy} onClick={() => void update(account, true)}>Disconnect</Button>
        </details>}
      </div>
      {cli === account.id && <div className="space-y-2"><p>Add this profile to your AWS CLI config. Sign in to ADP first; credentials refresh automatically.</p>
        <pre className="overflow-auto text-xs">{`[profile product-${account.id.slice(0, 8)}]\ncredential_process = adp aws session ${account.id} --product ${productId} --project ${projectId} --credential-process\nregion = ${account.scopes?.superplane_region ?? 'us-east-1'}`}</pre>
        <code>{`aws sts get-caller-identity --profile product-${account.id.slice(0, 8)}`}</code>
      </div>}
    </div>)}
  </div>;
}
