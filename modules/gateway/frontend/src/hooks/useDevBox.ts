/**
 * useDevBox — Issue #8094.
 *
 * The one ensure/poll/open-dashboard flow for the owner's canonical EC2 Dev Box,
 * shared by the chat action (`components/chat/OpenMyCrewBox`) and the Settings
 * page (`pages/settings/DevBox`) so the two cannot drift. Everything here talks to
 * the admission-only owner API in `modules/gateway/src/cloud_desktop/routes.py`:
 *
 *   GET  /cloud-desktops                      owned boxes (contract_version 1)
 *   GET  /cloud-desktops/policy               { admission_allowed, reason }
 *   GET  /cloud-desktops/crew-template        { template } (403 when EC2 Crew is not permitted)
 *   POST /cloud-desktops/ensure               { template, profile } + Idempotency-Key → EnsureResponse
 *   GET  /cloud-desktops/{id}                 desktop read (status/observed/desired, lease, generation, crew_bootstrap)
 *   GET  /cloud-desktops/{id}/operations/{op} OperationResponse { status, progress, error_class }
 *   GET  /cloud-desktops/{id}/resources       retained disks / snapshots
 *   POST /cloud-desktops/{id}/{start|stop|replace|release} + Idempotency-Key (release needs workspace_retention)
 *   GET  /crew/target                          verified Crew lease for the current host generation
 *
 * It never calls `/ssh-access`: that route mints short-lived credentials for the
 * CLI's ProxyCommand only, and nothing in the browser should ever hold them.
 *
 * Host enrollment (`components/chat/CrewHostEnrollment`) is the owner's action; this hook
 * only names the state (`crewTarget === 'crew_target_missing'`) so a page can offer it.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { apiClient } from '@/services/api';
import { resolveCrewDashboardDestination } from '@/services/crewDashboard';

export type DevBoxCost = {
  estimated_cost_usd: string;
  reconciled_cost_usd: string | null;
  total_cost_usd: string | null;
  coverage: string;
  retained_resources: Array<{ kind: string; size_gb: number | null }>;
};

export type DevBox = {
  desktop_id: string;
  name?: string | null;
  profile: string;
  template: string | null;
  template_revision?: number | null;
  status: string;
  observed_state: string;
  desired_state?: string;
  machine_generation: number;
  lease_expires_at?: string | null;
  /** "image" (baked AMI) or "user-data" (installed at first boot) — #8055. */
  crew_bootstrap?: 'image' | 'user-data' | string;
  /** Controller-verified Crew readiness when the desktop read carries it (#8056). */
  crew_ready?: boolean;
  /** On-box bootstrap receipt (/run/adp/crew-bootstrap.json) when the desktop read carries it; shape may grow. */
  crew_bootstrap_receipt?: { status?: string; profile_revision?: string; error?: string | null } | null;
  infrastructure_cost: DevBoxCost;
};

export type DevBoxOperation = {
  desktop_id: string;
  operation_id: string | null;
  status: string;
  progress: string;
  error_class?: string | null;
};

export type DevBoxPolicy = { contract_version: number; admission_allowed: boolean; reason: string | null };

export type DevBoxResource = {
  resource_id: string;
  resource_kind: string;
  provider_resource_id: string | null;
  machine_generation: number;
  retention_state: string;
  deletion_state: string | null;
  encrypted: boolean;
  size_gb: number | null;
};

export type DevBoxAction = 'start' | 'stop' | 'replace' | 'release';
export type WorkspaceRetention = 'retain' | 'delete';

export type LifecycleStep = 'requested' | 'launching' | 'running' | 'installing_crew' | 'enroll_host' | 'crew_ready';

/**
 * What GET /crew/target last said about this box:
 *   unknown              not asked yet
 *   ready                200 and the lease names exactly this desktop + generation
 *   crew_target_missing  404 — Crew is installed but this host has not been enrolled from the owner's browser
 *   lease_fenced         409 — the host lease exists but is fenced or not yet verified by the controller
 */
export type CrewTargetState = 'unknown' | 'ready' | 'crew_target_missing' | 'lease_fenced';
export type LifecycleEvent = { step: LifecycleStep; at: string; detail?: string };

/** Machine-readable failure plus the provider's own naming, for pages that show more than the code. */
export type DevBoxFailure = {
  code: string;
  /** `error_class` from the failed operation receipt, when the controller named one. */
  errorClass?: string | null;
  /** `progress` of the operation (or box status) when it failed — the step that broke. */
  progress?: string | null;
  /** Server `detail` text for HTTP refusals (403/409), already safe to show. */
  detail?: string | null;
};

type CrewTarget = { health: string; lease: { target_kind: string; target_ref: string; generation: number } };

const POLL_ATTEMPTS = 120;
const POLL_INTERVAL_MS = 1000;
const FAILURE_CODE = /^[a-z_]+$/;

export function costSummary(cost: DevBoxCost | null) {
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

/** Human sentence for a failure; names the controller's error class and the step, never raw JSON. */
export function describeFailure(failure: DevBoxFailure | null): string | null {
  if (!failure) return null;
  if (failure.code === 'crew_migration_blocked') {
    return 'Crew upgrade blocked: workspace compatibility is not verified; existing data is preserved.';
  }
  if (failure.code === 'crew_target_missing') return CREW_TARGET_SENTENCE.crew_target_missing;
  if (failure.code === 'lease_fenced') return CREW_TARGET_SENTENCE.lease_fenced;
  if (failure.code === 'popup_blocked') return 'The browser blocked the new tab. Use the "Open in new tab" link.';
  if (failure.detail) return failure.detail;
  // Names stay verbatim: they are the identifiers an operator will search the controller logs for.
  const named = failure.errorClass && failure.errorClass !== failure.code ? `${failure.code} — ${failure.errorClass}` : failure.code;
  return failure.progress ? `${named} at step “${failure.progress}”` : named;
}

/**
 * The settled state a box is in, derived from status + observed_state (+ desired_state when
 * present). Only `running` and `stopped` may offer state-changing actions; anything else is a
 * transition the controller owns (requested launch, replace in flight, start/stop not yet
 * observed) or a terminal state, and the page shows the lifecycle only.
 */
export type BoxState = 'running' | 'stopped' | 'transitioning' | 'failed' | 'released';

export function boxState(box: Pick<DevBox, 'status' | 'observed_state' | 'desired_state'> | null | undefined): BoxState | null {
  if (!box) return null;
  if (box.status === 'released') return 'released';
  if (box.status === 'failed') return 'failed';
  const settled = (state: 'running' | 'stopped') =>
    box.status === state && box.observed_state === state && (box.desired_state === undefined || box.desired_state === state);
  if (settled('running')) return 'running';
  if (settled('stopped')) return 'stopped';
  return 'transitioning';
}

/** One sentence per named Crew-target state, shared by the page and the chat action. */
export const CREW_TARGET_SENTENCE: Record<Exclude<CrewTargetState, 'unknown'>, string> = {
  ready: 'Crew is ready on this host.',
  crew_target_missing: 'Crew is installed; enroll this host from this browser to start it.',
  lease_fenced: 'Host enrolled; the controller has not verified Crew on this host yet (lease fenced).',
};

/** Classify a thrown apiClient error from GET /crew/target; null when it is not one of the named states. */
export function crewTargetError(error: unknown): Exclude<CrewTargetState, 'unknown' | 'ready'> | null {
  const status = httpStatus(error);
  if (status === 404) return 'crew_target_missing';
  if (status === 409) return 'lease_fenced';
  return null;
}

class DevBoxError extends Error {
  failure: DevBoxFailure;
  constructor(failure: DevBoxFailure) {
    super(failure.code);
    this.failure = failure;
  }
}

function asFailure(error: unknown): DevBoxFailure {
  if (error instanceof DevBoxError) return error.failure;
  if (error instanceof Error && FAILURE_CODE.test(error.message)) return { code: error.message };
  if (error && typeof error === 'object' && 'status' in error) {
    const detail = 'detail' in error && typeof error.detail === 'string' ? error.detail : null;
    return { code: 'desktop_request_refused', detail };
  }
  return { code: 'EC2 Crew unavailable' };
}

function httpStatus(error: unknown): number | null {
  return error && typeof error === 'object' && 'status' in error && typeof error.status === 'number' ? error.status : null;
}

const sleep = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));

function desktopPath(desktopId: string) {
  return `/cloud-desktops/${encodeURIComponent(desktopId)}`;
}

export function useDevBox({ autoLoad = false }: { autoLoad?: boolean } = {}) {
  const [box, setBox] = useState<DevBox | null>(null);
  const [cost, setCost] = useState<DevBoxCost | null>(null);
  const [policy, setPolicy] = useState<DevBoxPolicy | null>(null);
  const [resources, setResources] = useState<DevBoxResource[] | null>(null);
  const [phase, setPhase] = useState<string | null>(null);
  const [failure, setFailure] = useState<DevBoxFailure | null>(null);
  const [timeline, setTimeline] = useState<LifecycleEvent[]>([]);
  const [crewTarget, setCrewTarget] = useState<CrewTargetState>('unknown');
  /** A resolved dashboard URL the browser refused to open in a new tab; rendered as a visible link. */
  const [pendingDestination, setPendingDestination] = useState<string | null>(null);
  const [loading, setLoading] = useState(autoLoad);
  const request = useRef<AbortController | null>(null);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; request.current?.abort(); };
  }, []);

  const mark = useCallback((step: LifecycleStep, detail?: string) => {
    setTimeline(previous => previous.some(event => event.step === step) ? previous
      : [...previous, { step, at: new Date().toISOString(), detail }]);
  }, []);

  const adoptBox = useCallback((latest: DevBox) => { setBox(latest); setCost(latest.infrastructure_cost); }, []);

  /** Owned non-released boxes; the ensure contract allows at most one. */
  const listCurrent = useCallback(async (signal: AbortSignal): Promise<DevBox[]> => {
    const boxes = await apiClient.get<{ contract_version: number; items: DevBox[] }>('/cloud-desktops', signal);
    if (boxes.contract_version !== 1 || !Array.isArray(boxes.items)) throw new DevBoxError({ code: 'desktop_status_invalid' });
    return boxes.items.filter(item => item.status !== 'released');
  }, []);

  const pollOperation = useCallback(async (desktopId: string, operationId: string, signal: AbortSignal) => {
    for (let attempt = 0; attempt < POLL_ATTEMPTS && !signal.aborted; attempt++) {
      const operation = await apiClient.get<DevBoxOperation>(
        `${desktopPath(desktopId)}/operations/${encodeURIComponent(operationId)}`, signal,
      );
      if (operation.desktop_id !== desktopId || operation.operation_id !== operationId) throw new DevBoxError({ code: 'desktop_status_invalid' });
      setPhase(`EC2 operation: ${operation.progress}`);
      // The receipt exists, so the provider has been asked: that is "launching" even when the
      // first poll already reports the outcome.
      mark('launching', operation.progress);
      if (operation.status === 'failed') {
        throw new DevBoxError({
          code: operation.error_class === 'crew_migration_blocked' ? 'crew_migration_blocked' : 'desktop_operation_failed',
          errorClass: operation.error_class ?? null,
          progress: operation.progress,
        });
      }
      if (operation.status === 'succeeded') return;
      if (operation.status !== 'pending' && operation.status !== 'unknown') throw new DevBoxError({ code: 'desktop_status_invalid' });
      await sleep(POLL_INTERVAL_MS);
    }
    if (!signal.aborted) throw new DevBoxError({ code: 'desktop_operation_timeout' });
  }, [mark]);

  /**
   * Ask GET /crew/target once and record the named state. 200 must name exactly this box and
   * generation; anything else is a mismatch, never "ready".
   */
  const checkTarget = useCallback(async (current: DevBox, signal?: AbortSignal): Promise<CrewTargetState> => {
    let target: CrewTarget | null = null;
    try {
      target = await apiClient.get<CrewTarget>('/crew/target', signal);
    } catch (error) {
      const named = crewTargetError(error);
      if (!named) throw error;
      if (mounted.current) setCrewTarget(named);
      return named;
    }
    if (target.health !== 'ready' || target.lease?.target_kind !== 'ec2-instance' ||
        target.lease.target_ref !== current.desktop_id || target.lease.generation !== current.machine_generation) {
      if (mounted.current) setCrewTarget('unknown');
      throw new DevBoxError({ code: 'crew_target_mismatch' });
    }
    if (mounted.current) setCrewTarget('ready');
    return 'ready';
  }, []);

  /**
   * Ensure the canonical Crew box exists and is running, then wait until the controller
   * has verified Crew readiness for exactly this host generation. Resolves with the last
   * verified desktop read. Throws DevBoxError with a stable code (and the provider's
   * error_class/progress when an operation failed).
   */
  const ensureReady = useCallback(async (signal: AbortSignal): Promise<DevBox> => {
    setPhase('Checking your owned EC2 box…');
    const current = await listCurrent(signal);
    if (current.length > 1 || current.some(item => item.profile !== 'crew')) throw new DevBoxError({ code: 'desktop_profile_conflict' });
    const template = current.length ? current[0].template :
      (await apiClient.get<{ contract_version: number; template: string }>('/cloud-desktops/crew-template', signal)).template;
    if (typeof template !== 'string' || !template) throw new DevBoxError({ code: 'desktop_template_unavailable' });
    if (current.length) adoptBox(current[0]);
    const admitted = await apiClient.request<DevBoxOperation>('/cloud-desktops/ensure', {
      method: 'POST', body: { template, profile: 'crew' }, signal,
      headers: { 'Idempotency-Key': crypto.randomUUID() },
    });
    if (!admitted.desktop_id || (current.length && admitted.desktop_id !== current[0].desktop_id)) throw new DevBoxError({ code: 'desktop_status_invalid' });
    mark('requested', admitted.progress);
    if (admitted.operation_id !== null) {
      if (typeof admitted.operation_id !== 'string' || !admitted.operation_id) throw new DevBoxError({ code: 'desktop_status_invalid' });
      await pollOperation(admitted.desktop_id, admitted.operation_id, signal);
    }
    for (let attempt = 0; attempt < POLL_ATTEMPTS && !signal.aborted; attempt++) {
      const latest = await apiClient.get<DevBox>(desktopPath(admitted.desktop_id), signal);
      if (latest.desktop_id !== admitted.desktop_id || latest.profile !== 'crew' || !Number.isSafeInteger(latest.machine_generation) || latest.machine_generation < 1 ||
          (current.length && latest.machine_generation < current[0].machine_generation)) throw new DevBoxError({ code: 'desktop_status_invalid' });
      adoptBox(latest);
      if (latest.status === 'released' || latest.status === 'failed') {
        throw new DevBoxError({ code: 'desktop_operation_failed', progress: latest.status });
      }
      if (latest.status === 'running' && latest.observed_state === 'running') {
        mark('running');
        mark('installing_crew', latest.crew_bootstrap === 'user-data' ? 'user-data bootstrap' : undefined);
        setPhase('Machine running; waiting for verified Crew readiness…');
        const target = await checkTarget(latest, signal);
        if (target === 'crew_target_missing') {
          // Enrollment is an owner action in this browser; nothing to wait for until it happens.
          mark('enroll_host');
          throw new DevBoxError({ code: 'crew_target_missing' });
        }
        if (target === 'ready') {
          const verified = await apiClient.get<DevBox>(desktopPath(latest.desktop_id), signal);
          if (verified.desktop_id !== latest.desktop_id || verified.machine_generation !== latest.machine_generation ||
              verified.status !== 'running' || verified.observed_state !== 'running')
            throw new DevBoxError({ code: 'desktop_status_invalid' });
          adoptBox(verified);
          mark('enroll_host');
          mark('crew_ready');
          return verified;
        }
        setPhase(`Machine running; ${CREW_TARGET_SENTENCE.lease_fenced}`);
      } else setPhase(`Machine ${latest.status}; Crew readiness not verified.`);
      await sleep(POLL_INTERVAL_MS);
    }
    throw new DevBoxError({ code: 'crew_readiness_timeout' });
  }, [adoptBox, checkTarget, listCurrent, mark, pollOperation]);

  /** Runs `work` as the single in-flight request; reports failures through `failure`. */
  const run = useCallback(async <T>(work: (signal: AbortSignal) => Promise<T>, onFailure?: () => void): Promise<T | null> => {
    if (request.current) return null;
    const controller = new AbortController();
    request.current = controller;
    setFailure(null);
    try {
      return await work(controller.signal);
    } catch (error) {
      if (!controller.signal.aborted && mounted.current) {
        onFailure?.();
        setFailure(asFailure(error));
        setPhase(null);
      }
      return null;
    } finally {
      if (request.current === controller) request.current = null;
    }
  }, []);

  /** Load the owned box (plus resources) or, with no box, the admission policy. */
  const refresh = useCallback(async () => {
    const controller = new AbortController();
    try {
      const current = await listCurrent(controller.signal);
      if (current.length === 1 && current[0].profile === 'crew') {
        adoptBox(current[0]);
        setPolicy(null);
        if (current[0].status === 'running' && current[0].observed_state === 'running') {
          try { await checkTarget(current[0], controller.signal); } catch { /* mismatch is reported by the next provision() */ }
        } else {
          setCrewTarget('unknown');
        }
        try {
          const found = await apiClient.get<{ contract_version: number; items: DevBoxResource[] }>(`${desktopPath(current[0].desktop_id)}/resources`, controller.signal);
          if (mounted.current) setResources(Array.isArray(found.items) ? found.items : []);
        } catch {
          if (mounted.current) setResources(null);
        }
      } else if (current.length === 0) {
        setBox(null);
        setResources(null);
        const admission = await apiClient.get<DevBoxPolicy>('/cloud-desktops/policy', controller.signal);
        if (mounted.current) setPolicy(admission);
      } else {
        throw new DevBoxError({ code: 'desktop_profile_conflict' });
      }
    } catch (error) {
      if (mounted.current) setFailure(asFailure(error));
    } finally {
      if (mounted.current) setLoading(false);
    }
  }, [adoptBox, checkTarget, listCurrent]);

  useEffect(() => { if (autoLoad) void refresh(); }, [autoLoad, refresh]);

  /** Provision (or wake) the box and wait for verified Crew readiness; no dashboard tab. */
  const provision = useCallback(async () => {
    setCost(null);
    setTimeline([]);
    const ready = await run(signal => ensureReady(signal));
    if (ready) { setPhase(null); void refresh(); }
    return ready;
  }, [ensureReady, refresh, run]);

  /**
   * Ensure readiness, resolve the handoff destination, and only THEN open a tab on it.
   * Never opens a blank tab that waits: a tab opened before the destination is known sits
   * empty for as long as readiness takes (minutes, or forever when the host is not enrolled).
   * If the browser blocks the late window.open, the URL is kept in `pendingDestination`
   * for the caller to render as a visible "Open in new tab" link.
   */
  const openDashboard = useCallback(async (handoffUrl: string) => {
    setPendingDestination(null);
    setCost(null);
    setTimeline([]);
    return run(async signal => {
      await ensureReady(signal);
      const destination = await resolveCrewDashboardDestination(handoffUrl);
      setPhase(null);
      const tab = window.open(destination, '_blank', 'noopener,noreferrer');
      if (!tab) {
        setPendingDestination(destination);
        throw new DevBoxError({ code: 'popup_blocked' });
      }
      return destination;
    });
  }, [ensureReady, run]);

  /** Re-ask GET /crew/target for the current box (after host enrollment, or on demand). */
  const recheckTarget = useCallback(async () => {
    if (!box) return 'unknown' as CrewTargetState;
    try { return await checkTarget(box); } catch { return 'unknown' as CrewTargetState; }
  }, [box, checkTarget]);

  /** start | stop | replace | release with a fresh idempotency key; polls the receipt, then refreshes. */
  const act = useCallback(async (action: DevBoxAction, retention?: WorkspaceRetention) => {
    const target = box;
    if (!target) return null;
    if (action === 'release' && !retention) {
      setFailure({ code: 'workspace_retention_required' });
      return null;
    }
    return run(async signal => {
      setPhase(`Requesting ${action}…`);
      const receipt = await apiClient.request<DevBoxOperation>(`${desktopPath(target.desktop_id)}/${action}`, {
        method: 'POST', signal,
        body: action === 'release' ? { workspace_retention: retention } : undefined,
        headers: { 'Idempotency-Key': crypto.randomUUID() },
      });
      if (receipt.desktop_id !== target.desktop_id || typeof receipt.operation_id !== 'string' || !receipt.operation_id) {
        throw new DevBoxError({ code: 'desktop_status_invalid' });
      }
      await pollOperation(target.desktop_id, receipt.operation_id, signal);
      setPhase(null);
      await refresh();
      return receipt;
    });
  }, [box, pollOperation, refresh, run]);

  const cancel = useCallback(() => { request.current?.abort(); request.current = null; setPhase(null); }, []);

  return {
    box, cost, policy, resources, phase, failure, timeline, loading, crewTarget, pendingDestination,
    busy: phase !== null,
    enrollmentRequired: box?.status === 'running' && box.observed_state === 'running' && crewTarget === 'crew_target_missing',
    refresh, provision, openDashboard, recheckTarget, act, cancel,
  };
}
