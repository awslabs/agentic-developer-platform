import { useCallback, useEffect, useRef, useState } from 'react';
import type { SecurityConfiguration as Configuration, Versioned } from '@/services/l5Services';
import SecurityConfiguration from './SecurityConfiguration';
import SecurityBindings from './SecurityBindings';
import SecurityRuns from './SecurityRuns';
import SecurityResults from './SecurityResults';
import { ServiceJourney } from './L5ServiceJourney';
import DevOpsServiceTab from './DevOpsServiceTab';
import FinOpsServiceTab from './FinOpsServiceTab';
import TransformServiceTab from './TransformServiceTab';
import WellArchitectedServiceTab from './WellArchitectedServiceTab';

type Service = 'security' | 'devops' | 'finops' | 'transform' | 'well_architected';
interface Props { productId: string; projectId: string; tenantId: string; activeService?: Service; onServiceChange?: (service: Service) => void }

export default function ProductServices({ productId, projectId, tenantId, activeService, onServiceChange }: Props) {
  const [service, setService] = useState<Service>(activeService ?? 'security');
  useEffect(() => { if (activeService) setService(activeService); }, [activeService]);
  const chooseService = (value: Service) => { setService(value); onServiceChange?.(value); };

  const [configuration, setConfiguration] = useState<Versioned<Configuration> | null>(null);
  const [revoked, setRevoked] = useState(false);
  const [accessEpoch, setAccessEpoch] = useState(0);
  const accessDenied = useRef(false);
  const onAccessDenied = useCallback(() => { accessDenied.current = true; setRevoked(true); setConfiguration(null); }, []);
  const onRead = useCallback((value: Versioned<Configuration> | null) => {
    if (!accessDenied.current) setConfiguration(value);
  }, []);
  return <div className="space-y-5">
    <nav aria-label="Available Product services">
      <button type="button" aria-current={service === 'security' ? 'page' : undefined} onClick={() => chooseService('security')}>Security</button>
      <button type="button" aria-current={service === 'devops' ? 'page' : undefined} onClick={() => chooseService('devops')}>DevOps</button>
      <button type="button" aria-current={service === 'finops' ? 'page' : undefined} onClick={() => chooseService('finops')}>FinOps</button>
      <button type="button" aria-current={service === 'transform' ? 'page' : undefined} onClick={() => chooseService('transform')}>Transform</button>
      <button type="button" aria-current={service === 'well_architected' ? 'page' : undefined} onClick={() => chooseService('well_architected')}>Well-Architected</button>
    </nav>
    {service === 'well_architected' ? <WellArchitectedServiceTab key={`${tenantId}:${productId}:${projectId}`} productId={productId} projectId={projectId} tenantId={tenantId} /> : service === 'transform' ? <TransformServiceTab key={`${tenantId}:${productId}:${projectId}`} productId={productId} projectId={projectId} tenantId={tenantId} /> : service === 'finops' ? <FinOpsServiceTab key={`${tenantId}:${productId}:${projectId}`} productId={productId} projectId={projectId} tenantId={tenantId} /> : service === 'devops' ? <DevOpsServiceTab productId={productId} projectId={projectId} tenantId={tenantId} /> : <>
    {revoked ? <div role="alert">Security access is unavailable. Previously shown details have been removed.
      <button type="button" onClick={() => { setConfiguration(null); setAccessEpoch(current => current + 1); accessDenied.current = false; setRevoked(false); }}>Refresh Security access</button>
    </div> : <div key={accessEpoch} className="space-y-5">
      <ServiceJourney service="security">
        <SecurityConfiguration productId={productId} projectId={projectId} tenantId={tenantId} onRead={onRead} onAccessDenied={onAccessDenied}
          bindingsPanel={<SecurityBindings productId={productId} projectId={projectId} configuration={configuration} onAccessDenied={onAccessDenied} />}
          assessmentsPanel={<SecurityRuns productId={productId} projectId={projectId} configuration={configuration} onAccessDenied={onAccessDenied} />}
          resultsPanel={<SecurityResults productId={productId} projectId={projectId} configuration={configuration} onAccessDenied={onAccessDenied} />} />
      </ServiceJourney>
    </div>}
    </>}
  </div>;
}
