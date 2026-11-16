import { useCallback, useEffect, useState } from 'react';
import { ConnectAwsForm } from '@/components/aws/ConnectAwsForm';
import { Button } from '@/components/ui';
import { listCredentials, startAwsConnect, verifyAwsConnect, type CredentialItem } from '@/services/credentials';
import { listProductAws, productAwsSetup, productAwsTrust, shareProductAws, type ProductAwsConnection } from '@/services/productAws';

export default function ProductAwsSetup({ productId, onConnected }: { productId: string; onConnected: () => void }) {
  const [access, setAccess] = useState<'read-only' | 'deploy'>('read-only');
  const [pending, setPending] = useState<ProductAwsConnection[]>([]);
  const [personal, setPersonal] = useState<CredentialItem[]>([]);
  const [resume, setResume] = useState<ProductAwsConnection | null>(null);
  const [existing, setExisting] = useState('');
  const [trust, setTrust] = useState<{ credential_id: string; trust_policy: object } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const selectedAccess = resume?.scopes?.permission_tier ?? access;
  useEffect(() => {
    let active = true;
    Promise.all([listProductAws(productId), listCredentials()]).then(([shared, own]) => {
      if (!active) return;
      setPending(shared.filter(item => item.can_manage && item.scopes?.status !== 'verified' && !item.expires_at));
      setPersonal(own.filter(item => item.service === 'aws' && item.credential_type === 'aws_role' && item.scope === 'user' && !item.expires_at && item.scopes?.permission_tier !== 'deploy-bootstrap'));
    }).catch(() => { if (active) setError('Could not load saved AWS connections. Close and reopen to retry.'); });
    return () => { active = false; };
  }, [productId]);
  const setup = useCallback((id: string) => productAwsSetup(productId, id), [productId]);
  async function resumeSetup(id: string) {
    const account = pending.find(item => item.id === id);
    setResume(null); setTrust(null); setError('');
    if (account?.scopes?.source !== 'imported_role') { setResume(account ?? null); return; }
    setBusy(true);
    try { setTrust(await productAwsTrust(productId, id)); }
    catch { setError('Could not load the saved trust policy. Try again.'); }
    finally { setBusy(false); }
  }
  async function share() {
    setBusy(true); setError('');
    try { setTrust(await shareProductAws(productId, existing)); }
    catch { setError('Could not share this connection. Check that you own it and manage this product.'); }
    finally { setBusy(false); }
  }
  async function verifyShared() {
    if (!trust) return;
    setBusy(true); setError('');
    try {
      const result = await verifyAwsConnect({ credential_id: trust.credential_id, product_id: productId });
      if (result.status !== 'verified') throw new Error();
      onConnected(); setTrust(null);
    } catch { setError('AWS has not accepted shared access yet. Check that the role requires the product and tenant tags shown here.'); }
    finally { setBusy(false); }
  }
  return <div className="space-y-4">
    <p>Available to this product’s team and agents. Each person and agent receives a temporary AWS session.</p>
    {error && <p role="alert">{error}</p>}
    {pending.length > 0 && <label className="block">Resume setup
      <select className="product-profile-input" disabled={busy} value={resume?.id ?? trust?.credential_id ?? ''} onChange={event => void resumeSetup(event.target.value)}>
        <option value="">Connect a new account</option>{pending.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
      </select>
    </label>}
    {!trust && <ConnectAwsForm key={resume?.id ?? 'new'}
      initialConnection={resume ? { handle: resume.id, nickname: resume.label, accountId: resume.scopes?.account_id ?? '' } : undefined}
      onLaunch={async ({ nickname, accountId }) => {
        const result = await startAwsConnect({ nickname, account_id: accountId, product_id: productId, permission_tier: access });
        return { handle: result.credential_id, launch_url: result.launch_url };
      }}
      onVerify={async id => {
        const result = await verifyAwsConnect({ credential_id: id, product_id: productId });
        return { verified: result.status === 'verified', reason: result.status === 'verified' ? undefined : 'Shared AWS access could not be verified. Check the role setup and try again.' };
      }}
      onGetSetup={setup} onVerified={onConnected}
      infoText={selectedAccess === 'deploy' ? 'Creates a shared role with AWS PowerUserAccess for changes to resources in this account. IAM administration requires separately configured permissions.' : 'Creates a shared role with AWS ReadOnlyAccess. The AWS administrator can review the setup before applying it.'}
    >{locked => <label className="block">Access
      <select className="product-profile-input" value={selectedAccess} disabled={locked} onChange={event => setAccess(event.target.value as typeof access)}>
        <option value="read-only">Read-only</option><option value="deploy">Deploy</option>
      </select>
    </label>}</ConnectAwsForm>}
    {personal.length > 0 && <details><summary>Share an existing personal connection</summary>
      <div className="space-y-3 pt-3">
        <p>The connection will belong to this product. Update its AWS trust policy, then verify to enable team access.</p>
        <select aria-label="Personal AWS connection" className="product-profile-input" value={existing} disabled={busy || !!trust} onChange={event => setExisting(event.target.value)}>
          <option value="">Choose an account</option>{personal.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
        </select>
        {!trust && <Button variant="secondary" disabled={!existing || busy} onClick={() => void share()}>Share with this product</Button>}
      </div>
    </details>}
    {trust && <><p>Give this trust policy to your AWS administrator:</p><pre className="overflow-auto text-xs">{JSON.stringify(trust.trust_policy, null, 2)}</pre>
      <Button disabled={busy} onClick={() => void verifyShared()}>Verify shared access</Button></>}
  </div>;
}
