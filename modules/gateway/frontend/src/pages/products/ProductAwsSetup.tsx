import { useCallback, useEffect, useState } from 'react';
import { ConnectAwsForm } from '@/components/aws/ConnectAwsForm';
import { Button } from '@/components/ui';
import { listCredentials, startAwsConnect, verifyAwsConnect, type CredentialItem, type SuperplaneAwsTarget } from '@/services/credentials';
import { listProductAws, productAwsSetup, productAwsTrust, shareProductAws, type ProductAwsConnection } from '@/services/productAws';

export default function ProductAwsSetup({ productId, onConnected }: { productId: string; onConnected: () => void }) {
  const [access, setAccess] = useState<'read-only' | 'deploy'>('read-only');
  const [purpose, setPurpose] = useState<'general' | 'superplane'>('general');
  const [target, setTarget] = useState<SuperplaneAwsTarget>({ region: '', cluster_name: '', vpc_id: '', cluster_security_group_id: '', connection_name: '' });
  const [pending, setPending] = useState<ProductAwsConnection[]>([]);
  const [personal, setPersonal] = useState<CredentialItem[]>([]);
  const [resume, setResume] = useState<ProductAwsConnection | null>(null);
  const [existing, setExisting] = useState('');
  const [trust, setTrust] = useState<{ credential_id: string; trust_policy: object } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const selectedPurpose = resume ? (resume.scopes?.purpose ?? 'general') : purpose;
  const selectedTarget: SuperplaneAwsTarget = resume ? {
    region: resume.scopes?.superplane_region ?? '',
    cluster_name: resume.scopes?.superplane_cluster_name ?? '',
    vpc_id: resume.scopes?.superplane_vpc_id ?? '',
    cluster_security_group_id: resume.scopes?.superplane_cluster_security_group_id ?? '',
    connection_name: resume.scopes?.superplane_connection_name ?? '',
  } : target;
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
        const result = await startAwsConnect({ nickname, account_id: accountId, product_id: productId, permission_tier: purpose === 'superplane' ? 'read-only' : access,
          ...(purpose === 'superplane' ? { purpose, superplane_target: target } : {}),
        });
        return { handle: result.credential_id, launch_url: result.launch_url };
      }}
      onVerify={async id => {
        const result = await verifyAwsConnect({ credential_id: id, product_id: productId });
        return { verified: result.status === 'verified', reason: result.status === 'verified' ? undefined : verificationMessage(result.reason) };
      }}
      extraFieldsValid={selectedPurpose !== 'superplane' || (
        /^(us|eu|ap|ca|sa|me|af|il|mx)-[a-z]+-[0-9]+$/.test(selectedTarget.region)
        && /^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$/.test(selectedTarget.cluster_name)
        && /^vpc-(?:[0-9a-f]{8}|[0-9a-f]{17})$/.test(selectedTarget.vpc_id)
        && /^sg-(?:[0-9a-f]{8}|[0-9a-f]{17})$/.test(selectedTarget.cluster_security_group_id)
        && /^[a-z][a-z0-9-]{1,38}[a-z0-9]$/.test(selectedTarget.connection_name)
      )}
      onGetSetup={setup} onVerified={onConnected}
      infoText={selectedPurpose === 'superplane' ? 'Creates a scoped role for the selected existing EKS cluster and its Lattice networking resources. Verification checks AWS trust and cluster details. Private connectivity and Kubernetes access must be checked before workspace registration.' : selectedAccess === 'deploy' ? 'Creates a shared role with AWS PowerUserAccess for changes to resources in this account. IAM administration requires separately configured permissions.' : 'Creates a shared role with AWS ReadOnlyAccess. The AWS administrator can review the setup before applying it.'}
    >{locked => <div className="space-y-3">
      <label className="block">Purpose
        <select className="product-profile-input" value={selectedPurpose} disabled={locked} onChange={event => setPurpose(event.target.value as typeof purpose)}>
          <option value="general">General AWS access</option><option value="superplane">Superplane — existing cluster</option>
        </select>
      </label>
      {selectedPurpose === 'superplane' ? <>
        <p>Enter the existing cluster details from EKS. Use the same connection name in the networking setup.</p>
        {([
          ['region', 'AWS region'], ['cluster_name', 'EKS cluster name'], ['vpc_id', 'Cluster VPC ID'],
          ['cluster_security_group_id', 'Cluster security group ID'], ['connection_name', 'Networking connection name'],
        ] as const).map(([field, label]) => <label className="block" key={field}>{label}
          <input className="product-profile-input" required disabled={locked} value={selectedTarget[field]}
            onChange={event => setTarget(previous => ({ ...previous, [field]: event.target.value.trim() }))} />
        </label>)}
        <p>The cluster owner applies this role using the AWS launch or downloaded CloudFormation package. This does not create the network connection or grant Kubernetes access.</p>
      </> : <label className="block">Access
      <select className="product-profile-input" value={selectedAccess} disabled={locked} onChange={event => setAccess(event.target.value as typeof access)}>
        <option value="read-only">Read-only</option><option value="deploy">Deploy</option>
      </select>
    </label>}
    </div>}</ConnectAwsForm>}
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

function verificationMessage(reason?: string): string {
  const messages: Record<string, string> = {
    superplane_target_invalid: 'Saved cluster details are invalid. Create a connection with the correct target.',
    superplane_target_mismatch: 'The cluster does not match the saved account, region, VPC or security group. Check the target details.',
    superplane_target_not_ready: 'The cluster must be ACTIVE and have its private endpoint enabled by its owner.',
    superplane_target_unavailable: 'Could not describe the EKS cluster. Check its name, region and the role’s DescribeCluster permission, then retry.',
  };
  return messages[reason ?? ''] ?? 'Shared AWS access could not be verified. Check the role setup and try again.';
}
