import { useState } from 'react';
import { Button, Modal } from '@/components/ui';
import { ProviderIcon } from '@/components/ui/ProviderIcon';
import ProductConnectionSetup from './ProductConnectionSetup';
import ProductGitlabHome from './ProductGitlabHome';
import ProductGitlabCreate from './ProductGitlabCreate';
import ProductSources, { type SourceIntent } from './ProductSources';
import ProductEnvironmentChoice, { type EnvironmentChoice } from './ProductEnvironmentChoice';

type Props = { productId: string; projectId: string; kind: 'repository' | 'aws'; initialProvider?: 'github'; onSaved: () => void; onClose: () => void };

export default function ProductAddResource({ productId, projectId, kind, initialProvider, onSaved, onClose }: Props) {
  const [provider, setProvider] = useState<SourceIntent | null>(kind === 'aws' ? 'aws' : initialProvider ?? null);
  const [setup, setSetup] = useState(false);
  const [browsing, setBrowsing] = useState(false);
  const [creating, setCreating] = useState(false);
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  const [environment, setEnvironment] = useState<EnvironmentChoice | null>(null);
  const title = kind === 'aws' ? 'Add AWS account' : provider === 'github' ? 'Add GitHub repository' : provider === 'managed_gitlab' ? 'ADP GitLab repositories' : 'Add repository';

  return <Modal isOpen title={title} size={provider ? 'xl' : 'md'} closeOnOverlayClick={false} onClose={() => { if (!busy) onClose(); }}>
    <div className="product-workspace product-add-resource space-y-4">
      {!provider ? <><p>Where is your repository?</p><div className="product-add-connection-options">
        <button type="button" onClick={() => setProvider('github')}><ProviderIcon provider="github" /><span><strong>GitHub</strong><span className="block product-muted">Add a repository from your organization.</span></span></button>
        <button type="button" onClick={() => setProvider('managed_gitlab')}><ProviderIcon provider="gitlab" /><span><strong>ADP GitLab</strong><span className="block product-muted">Add or create a repository in this product’s space.</span></span></button>
      </div></> : <>
        {kind === 'repository' && <button type="button" className="product-text-button" disabled={busy} onClick={() => { setProvider(null); setSetup(false); setBrowsing(false); setCreating(false); }}>Change repository provider</button>}
        {provider === 'aws' && <ProductEnvironmentChoice value={environment} onChange={setEnvironment} disabled={busy} />}
        {setup && provider !== 'managed_gitlab' ? <ProductConnectionSetup embedded productId={productId} projectId={projectId} initialService={provider} onSaved={onSaved} onClose={() => { setSetup(false); setRevision(value => value + 1); }} /> : <>
          {provider === 'managed_gitlab' ? <ProductGitlabHome productId={productId} disabled={busy} onBrowse={() => { setBrowsing(true); setCreating(false); }} onCreate={() => { setCreating(true); setBrowsing(false); }} /> : <>
            <p>{provider === 'aws' ? 'Choose an existing AWS account or connect a new one.' : 'Choose your GitHub organization, then add the repository this product uses.'}</p>
            <Button variant="secondary" disabled={busy} onClick={() => setSetup(true)}>{provider === 'aws' ? 'Connect a new AWS account' : 'Connect GitHub'}</Button>
          </>}
          {provider === 'managed_gitlab' && creating && <ProductGitlabCreate productId={productId} projectId={projectId} onBusyChange={setBusy} onCreated={() => { onSaved(); onClose(); }} />}
          {(provider !== 'managed_gitlab' || browsing) && <ProductSources key={`${provider}:${revision}`} productId={productId} projectId={projectId} intent={provider} onSaved={onSaved} onBusyChange={setBusy}
            environmentSelection={provider === 'aws' ? environment : undefined} />}
        </>}
      </>}
      <div className="flex justify-end"><Button variant="secondary" disabled={busy} onClick={onClose}>Done</Button></div>
    </div>
  </Modal>;
}
