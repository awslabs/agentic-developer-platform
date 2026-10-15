import { useEffect, useRef, useState } from 'react';
import { apiClient } from '@/services/api';
import { resolveCrewDashboardDestination } from '@/services/crewDashboard';
type Cost = {
  estimated_cost_usd: string;
  reconciled_cost_usd: string | null;
  total_cost_usd: string | null;
  coverage: string;
  retained_resources: Array<{ kind: string; size_gb: number | null }>;
};
type Box = {
  desktop_id: string;
  profile: string;
  template: string | null;
  status: string;
  observed_state: string;
  machine_generation: number;
  infrastructure_cost: Cost;
};
type Operation = { desktop_id: string; operation_id: string | null; status: string; progress: string; error_class: string | null };
type CrewTarget = { health: string; lease: { target_kind: string; target_ref: string; generation: number } };
function costSummary(cost: Cost | null) {
  if (!cost) return 'Infrastructure cost: not yet observed.';
  const retained = cost.retained_resources?.filter(resource => resource.kind === 'workspace_disk' || resource.kind === 'snapshot') ?? [];
  const storage = retained.length
    ? ` Retained storage: ${retained.map(resource => `${resource.kind} (${resource.size_gb ?? 'unknown'} GB)`).join(', ')}; storage may still incur charges.`
    : '';
  const estimate = `Estimated usage: $${cost.estimated_cost_usd}.`;
  const reconciled = cost.reconciled_cost_usd === null ? '' : ` Reconciled usage: $${cost.reconciled_cost_usd}.`;
  const total = cost.total_cost_usd === null ? ' Total cost unknown.' : ` Reported total: $${cost.total_cost_usd}.`;
  return `${estimate}${reconciled}${total} Coverage: ${cost.coverage}.${storage}`;
}
export default function OpenMyCrewBox({ handoffUrl }: { handoffUrl: string }) {
  const [phase, setPhase] = useState<string | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [cost, setCost] = useState<Cost | null>(null);
  const request = useRef<AbortController | null>(null);
  const reservedTab = useRef<Window | null>(null);
  useEffect(() => () => { request.current?.abort(); reservedTab.current?.close(); }, []);
  function openBox() {
    if (request.current) return;
    const tab = window.open('', '_blank');
    if (!tab) { setFailure('Allow pop-ups to open your Crew.'); return; }
    tab.opener = null;
    reservedTab.current = tab;
    const controller = new AbortController();
    request.current = controller;
    setFailure(null);
    setCost(null);
    setPhase('Checking your owned EC2 box…');
    void (async () => {
      const boxes = await apiClient.get<{ contract_version: number; items: Box[] }>('/cloud-desktops', controller.signal);
      if (boxes.contract_version !== 1 || !Array.isArray(boxes.items)) throw new Error('desktop_status_invalid');
      const current = boxes.items.filter(box => box.status !== 'released');
      if (current.length > 1 || current.some(box => box.profile !== 'crew')) throw new Error('desktop_profile_conflict');
      const template = current.length ? current[0].template :
        (await apiClient.get<{ contract_version: number; template: string }>('/cloud-desktops/crew-template', controller.signal)).template;
      if (typeof template !== 'string' || !template) throw new Error('desktop_template_unavailable');
      if (current.length) setCost(current[0].infrastructure_cost);
      const admitted = await apiClient.request<Operation>('/cloud-desktops/ensure', {
        method: 'POST', body: { template, profile: 'crew' }, signal: controller.signal,
        headers: { 'Idempotency-Key': crypto.randomUUID() },
      });
      if (!admitted.desktop_id || (current.length && admitted.desktop_id !== current[0].desktop_id)) throw new Error('desktop_status_invalid');
      if (admitted.operation_id !== null) {
        if (typeof admitted.operation_id !== 'string' || !admitted.operation_id) throw new Error('desktop_status_invalid');
        let completed = false;
        for (let attempt = 0; attempt < 120 && !controller.signal.aborted; attempt++) {
          const operation: Operation = await apiClient.get<Operation>(
            `/cloud-desktops/${encodeURIComponent(admitted.desktop_id)}/operations/${encodeURIComponent(admitted.operation_id)}`, controller.signal,
          );
          if (operation.desktop_id !== admitted.desktop_id || operation.operation_id !== admitted.operation_id) throw new Error('desktop_status_invalid');
          setPhase(`EC2 operation: ${operation.progress}`);
          if (operation.status === 'failed') {
            if (operation.error_class === 'crew_migration_blocked') throw new Error('crew_migration_blocked');
            throw new Error('desktop_operation_failed');
          }
          if (operation.status === 'succeeded') { completed = true; break; }
          if (operation.status !== 'pending' && operation.status !== 'unknown') throw new Error('desktop_status_invalid');
          await new Promise(resolve => setTimeout(resolve, 1000));
        }
        if (!completed) throw new Error('desktop_operation_timeout');
      }
      for (let attempt = 0; attempt < 120 && !controller.signal.aborted; attempt++) {
        const box = await apiClient.get<Box>(`/cloud-desktops/${encodeURIComponent(admitted.desktop_id)}`, controller.signal);
        if (box.desktop_id !== admitted.desktop_id || box.profile !== 'crew' || !Number.isSafeInteger(box.machine_generation) || box.machine_generation < 1 ||
            (current.length && box.machine_generation < current[0].machine_generation)) throw new Error('desktop_status_invalid');
        setCost(box.infrastructure_cost);
        if (box.status === 'released' || box.status === 'failed') throw new Error('desktop_operation_failed');
        if (box.status === 'running' && box.observed_state === 'running') {
          setPhase('Machine running; waiting for verified Crew readiness…');
          let target: CrewTarget | null = null;
          try {
            target = await apiClient.get<CrewTarget>('/crew/target', controller.signal);
          } catch (error) {
            if (!error || typeof error !== 'object' || !('status' in error) ||
                (error.status !== 404 && error.status !== 409)) throw error;
          }
          if (target) {
            if (target.health !== 'ready' || target.lease?.target_kind !== 'ec2-instance' ||
                target.lease.target_ref !== box.desktop_id || target.lease.generation !== box.machine_generation)
              throw new Error('crew_target_mismatch');
            const latest = await apiClient.get<Box>(`/cloud-desktops/${encodeURIComponent(box.desktop_id)}`, controller.signal);
            if (latest.desktop_id !== box.desktop_id || latest.machine_generation !== box.machine_generation || latest.status !== 'running' || latest.observed_state !== 'running')
              throw new Error('desktop_status_invalid');
            setCost(latest.infrastructure_cost);
            tab.location.href = await resolveCrewDashboardDestination(handoffUrl);
            reservedTab.current = null;
            setPhase(null);
            return;
          }
        } else setPhase(`Machine ${box.status}; Crew readiness not verified.`);
        await new Promise(resolve => setTimeout(resolve, 1000));
      }
      if (!controller.signal.aborted) throw new Error('crew_readiness_timeout');
    })().catch(error => {
      if (!controller.signal.aborted) {
        tab.close();
        reservedTab.current = null;
        setFailure(error instanceof Error && /^[a-z_]+$/.test(error.message) ? error.message : 'EC2 Crew unavailable');
        setPhase(null);
      }
    }).finally(() => { if (request.current === controller) request.current = null; });
  }
  return <section aria-label="EC2 Crew">
    <button type="button" onClick={openBox} disabled={phase !== null}>Open my EC2 Crew</button>
    {phase && <p role="status">{phase}</p>}
    {failure && <p role="alert">{failure === 'crew_migration_blocked'
      ? 'Crew upgrade blocked: workspace compatibility is not verified; existing data is preserved.' : failure} <button type="button" onClick={openBox}>Retry</button></p>}
    <p>{costSummary(cost)}</p>
  </section>;
}
