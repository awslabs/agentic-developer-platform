import { useEffect, useRef, useState } from 'react';
import { Modal } from '@/components/ui';
import { ProviderIcon } from '@/components/ui/ProviderIcon';
import Connections from '@/pages/settings/Connections';
import ConnectAws from '@/pages/settings/ConnectAws';
import JiraContextSources from './JiraContextSources';
import type { ConnectionService, ProductConnectionContext } from '@/services/productConnectionSetup';

const services: { id: ConnectionService; name: string; description: string }[] = [
  { id: 'github', name: 'GitHub', description: 'Connect repositories through the GitHub App.' },
  { id: 'aws', name: 'AWS account', description: 'Create an access role and verify the connection.' },
  { id: 'jira', name: 'Jira', description: 'Set up shared access, then choose projects and boards.' },
  { id: 'slack', name: 'Slack', description: 'Connect your Slack account for agent tools.' },
];

type Props = ProductConnectionContext & { onClose: () => void; onSaved: () => void; initialService?: ConnectionService };

export default function ProductConnectionSetup({ productId, projectId, onClose, onSaved, initialService }: Props) {
  const [service, setService] = useState<ConnectionService | null>(initialService ?? null);
  const selected = services.find(item => item.id === service);
  const content = useRef<HTMLDivElement>(null);
  useEffect(() => { content.current?.focus(); }, [service]);

  return <Modal isOpen onClose={onClose} title={selected ? `Connect ${selected.name}` : 'Add connection'} size={selected ? 'xl' : 'md'} closeOnOverlayClick={false}>
    <div ref={content} tabIndex={-1} className="product-connection-setup space-y-4 outline-none">
      {!selected ? <>
        <SetupProgress step={1} />
        <p>Choose a service to set it up here. Existing connections remain available in your Product.</p>
        <div className="product-add-connection-options">
          {services.map(item => <button key={item.id} type="button" aria-label={item.name} onClick={() => setService(item.id)}>
            <ProviderIcon provider={item.id} /><span><strong className="block">{item.name}</strong><span className="block text-sm">{item.description}</span></span>
          </button>)}
        </div>
      </> : <ConnectionStep key={selected.id} service={selected.id} productId={productId} projectId={projectId} onSaved={onSaved} onClose={onClose} onBack={() => setService(null)} />}
    </div>
  </Modal>;
}

function SetupProgress({ step }: { step: number }) {
  return <ol aria-label="Connection setup progress" className="flex flex-wrap gap-4 text-sm">
    {['Choose service', 'Configure and verify', 'Ready'].map((label, index) => <li key={label} aria-current={step === index + 1 ? 'step' : undefined}>{index + 1}. {label}</li>)}
  </ol>;
}

function ConnectionStep({ service, productId, projectId, onSaved, onClose, onBack }: Props & { service: ConnectionService; onBack: () => void }) {
  const [ready, setReady] = useState(false);
  const connected = () => { setReady(true); onSaved(); };
  return <>
        <SetupProgress step={ready ? 3 : 2} />
        <p>{service === 'jira' ? 'Shared access belongs to this Product. A platform administrator manages the credentials; members choose the Jira sources.'
          : service === 'slack' ? 'This connects your Slack account with the permissions you approve. Product members do not inherit your account access.'
            : service === 'aws' ? 'Create and verify access here. AWS opens in another tab when you authorize the role.'
              : 'Use the existing GitHub App to connect repositories. GitHub may ask you to authorize access; setup returns here afterward.'}</p>
        {service === 'jira' && <JiraContextSources productId={productId} projectId={projectId} onSaved={onSaved} setup onReadyChange={setReady} />}
        {service === 'aws' && <ConnectAws embedded onConnected={connected} />}
        {(service === 'github' || service === 'slack') && <Connections service={service} productContext={{ productId, projectId }} onReadyChange={setReady} />}
        {ready && <p role="status" className="rounded border border-green-300 bg-green-50 p-3 text-green-900">{service === 'jira' ? 'Jira sources are connected for this Product.' : service === 'slack' ? 'Your Slack account is verified and available to agent tools.' : 'Connection available. Return to your Product to choose its sources.'}</p>}
        <div className="flex flex-wrap justify-between gap-3 border-t pt-4">
          <button type="button" className="rounded border px-3 py-2" onClick={onBack}>Choose another service</button>
          <button type="button" className="rounded border px-3 py-2" onClick={onClose}>{ready ? 'Done — return to Product' : 'Close setup'}</button>
        </div>
      </>;
}
