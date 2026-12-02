import { useCallback, useEffect, useRef, useState } from 'react';
import { TaskEventStream } from '@/components/TaskEventStream';
import { confirmedPublicationAmendment, hasPublicationAmendment, SecurityContinuumAmendment } from './SecurityContinuumAmendment';
import { confirmedRemediationCi, ciNeedsAttention, SecurityContinuumCi } from './SecurityContinuumCi';
import SecurityContinuumSource from './SecurityContinuumSource';
import { SecurityBadge, securityLocationLabel } from './SecurityPresentation';
import { getContinuumRemediationContext, getContinuumRemediationStatus, planContinuumRemediationRescan,
  prepareContinuumRemediation, startContinuumRemediationRescan, startContinuumRemediationTask,
  verifyContinuumRemediation, uploadContinuumPatchArtifacts, mergeContinuumRemediation,
  getContinuumRemediationAttempts, retryContinuumRemediation, repairContinuumCi, continueContinuumPublication,
  type SecurityResult, type SecurityRemediationReceipt, type SecurityRemediationContext, type ContinuumArtifact,
  type SecurityRemediationAttempt, type SecurityRemediationAttempts, type SecurityFinding } from '@/services/l5Services';

const stopped = new Set(['failed', 'partial', 'cancelled', 'blocked', 'expired', 'outcome_unknown']);
function confirmedContinuation(receipt: SecurityRemediationReceipt) {
  const value = receipt.continuation;
  const timestamp = (input: unknown) => typeof input === 'string' && Number.isFinite(Date.parse(input));
  if (!value || value.schema !== 'continuum-continuation/v1' || value.mode !== 'server'
    || typeof value.operation_id !== 'string' || !value.operation_id
    || !['queued', 'running', 'waiting', 'blocked', 'unknown', 'complete'].includes(value.state)
    || !['waiting_task', 'waiting_validation', 'waiting_publication', 'waiting_scan', 'waiting_ci', 'waiting_merge', 'complete'].includes(value.stage)
    || (value.reason_code !== null && typeof value.reason_code !== 'string')
    || !timestamp(value.updated_at) || !timestamp(value.expires_at)
    || (value.retry_at !== null && !timestamp(value.retry_at))) return null;
  return value;
}
function activeContinuation(receipt: SecurityRemediationReceipt) {
  const value = confirmedContinuation(receipt);
  return Boolean(value && (['queued', 'running', 'waiting'].includes(value.state) || (value.state === 'unknown' && value.retry_at !== null)));
}
function confirmedPublicationPhase(receipt: SecurityRemediationReceipt) {
  const phase = receipt.publication_phase;
  if (!phase || phase.schema !== 'remediation-publication-phase/v1'
    || typeof phase.operation_id !== 'string' || !phase.operation_id || phase.source_task_id !== receipt.task_id
    || !['queued', 'running', 'confirmed', 'unknown', 'blocked'].includes(phase.state)
    || phase.task_resumed !== false || phase.validation_reexecuted !== false
    || (phase.diagnostic && (typeof phase.diagnostic.stage !== 'string' || typeof phase.diagnostic.category !== 'string'
      || (phase.diagnostic.http_status !== null && (!Number.isInteger(phase.diagnostic.http_status) || phase.diagnostic.http_status < 100 || phase.diagnostic.http_status > 599))))
    || !Number.isInteger(phase.retained_check_count) || phase.retained_check_count < 1
    || !Number.isInteger(phase.retained_validation_count) || phase.retained_validation_count < 1
    || !Number.isFinite(Date.parse(phase.updated_at)) || !Number.isFinite(Date.parse(phase.expires_at))) return null;
  return phase;
}
function confirmedPublicationRefRecovery(receipt: SecurityRemediationReceipt) {
  const phase = confirmedPublicationPhase(receipt);
  const recovery = receipt.publication_ref_recovery;
  if (!phase || phase.state !== 'unknown' || phase.diagnostic?.stage !== 'ref_create' || phase.diagnostic.http_status !== 403
    || !recovery || recovery.schema !== 'remediation-publication-ref-recovery/v1'
    || typeof recovery.operation_id !== 'string' || !recovery.operation_id || recovery.operation_id === phase.operation_id
    || typeof recovery.source_task_id !== 'string' || !recovery.source_task_id
    || recovery.publication_operation_id !== phase.operation_id || recovery.source_task_id !== receipt.task_id
    || !['queued', 'running', 'unknown', 'confirmed'].includes(recovery.state)
    || (recovery.reason_code !== null && typeof recovery.reason_code !== 'string')
    || recovery.prior_git_objects !== 'may_exist' || recovery.task_resumed !== false || recovery.validation_reexecuted !== false
    || (recovery.diagnostic && (typeof recovery.diagnostic.stage !== 'string' || typeof recovery.diagnostic.category !== 'string'
      || (recovery.diagnostic.http_status !== null && (!Number.isInteger(recovery.diagnostic.http_status)
        || recovery.diagnostic.http_status < 100 || recovery.diagnostic.http_status > 599))))
    || typeof recovery.updated_at !== 'string' || typeof recovery.expires_at !== 'string'
    || !Number.isFinite(Date.parse(recovery.updated_at)) || !Number.isFinite(Date.parse(recovery.expires_at))) return null;
  return recovery;
}
function publicationRefRecoveryAvailable(receipt: SecurityRemediationReceipt) {
  const phase = confirmedPublicationPhase(receipt);
  return receipt.publication_ref_recovery_available === true && !('publication_ref_recovery' in receipt)
    && typeof receipt.task_id === 'string' && Boolean(receipt.task_id)
    && phase?.state === 'unknown' && phase.diagnostic?.stage === 'ref_create' && phase.diagnostic.http_status === 403;
}
function finished(receipt: SecurityRemediationReceipt) {
  if (ciNeedsAttention(receipt)) return true;
  const amendment = confirmedPublicationAmendment(receipt);
  if (hasPublicationAmendment(receipt) && (!amendment || ['unknown', 'blocked'].includes(amendment.state))) return true;
  if (amendment && ['prepared', 'running'].includes(amendment.state)) return false;
  const awaitingChecks = confirmedRemediationCi(receipt)?.state === 'pending';
  if (receipt.merge && (['merged', 'outcome_unknown'].includes(receipt.merge.state)
    || (receipt.merge.state === 'blocked' && !awaitingChecks))) return true;
  const phase = confirmedPublicationPhase(receipt);
  const recovery = confirmedPublicationRefRecovery(receipt);
  if ('publication_ref_recovery' in receipt && (!recovery || recovery.state === 'unknown')) return true;
  if ('publication_phase' in receipt && (!phase || (!recovery && ['unknown', 'blocked'].includes(phase.state)))) return true;
  return (receipt.delivery_mode !== 'auto_merge' && confirmedRemediationCi(receipt)?.state === 'passed'
      && (receipt.fixed || (receipt.state === 'pr_ready_unverified' && !receipt.auto_rescan)))
    || receipt.state === 'findings_remain' || stopped.has(receipt.state)
    || (!phase && stopped.has(receipt.task_observation?.state ?? '')) || stopped.has(receipt.candidate_run_state ?? '')
    || stopped.has(receipt.rescan_readiness?.state ?? '');
}
function progress(receipt: SecurityRemediationReceipt, serverManaged = false) {
  const amendment = confirmedPublicationAmendment(receipt);
  if (hasPublicationAmendment(receipt) && !amendment) return 'CI correction status needs confirmation';
  if (amendment?.state === 'unknown') return 'CI correction outcome needs confirmation';
  if (amendment?.state === 'blocked') return 'CI correction needs attention';
  if (amendment && ['prepared', 'running'].includes(amendment.state)) {
    const continuation = confirmedContinuation(receipt);
    if (serverManaged && !continuation) return 'Automatic workflow status needs confirmation';
    if (continuation?.state === 'blocked') return 'Automatic workflow needs attention';
    if (continuation?.state === 'unknown') return 'Automatic workflow outcome needs confirmation';
    if (continuation && Date.parse(continuation.expires_at) <= Date.now()) return 'Workflow permission has expired; confirm the saved outcome';
    return amendment.state === 'prepared' ? 'CI correction prepared' : 'Correcting the pull request’s CI workflow';
  }
  const ci = confirmedRemediationCi(receipt);
  if ('ci' in receipt && !ci) return 'CI status needs confirmation';
  if (ci?.state === 'blocked') return 'CI failed or blocked; pull request remains open';
  if (receipt.merge?.state === 'merged') {
    if (!receipt.auto_rescan && ci?.state === 'passed') return 'Merged after CI; no rescan requested';
    return receipt.fixed ? 'Merged; fix verified in the scanned revision' : 'Merged; security verification pending';
  }
  if (receipt.merge?.state === 'outcome_unknown') return 'Merge outcome needs confirmation';
  if (receipt.merge?.state === 'blocked' && ci?.state !== 'pending') return 'Automatic merge needs attention';
  if (receipt.fixed && receipt.delivery_mode !== 'auto_merge') return 'Fix verified by a complete scan';
  if (receipt.state === 'findings_remain') return 'Verification scan completed; findings remain';
  if (stopped.has(receipt.candidate_run_state ?? '')) return 'Verification scan needs attention';
  if (stopped.has(receipt.rescan_readiness?.state ?? '')) return 'Provider readiness check needs attention';
  const phase = confirmedPublicationPhase(receipt);
  const recovery = confirmedPublicationRefRecovery(receipt);
  if ('publication_ref_recovery' in receipt && !recovery) return 'Publication recovery status needs confirmation';
  if ('publication_phase' in receipt && !phase) return 'Publication recovery status needs confirmation';
  if (recovery?.state === 'unknown') return 'Publication recovery outcome needs confirmation';
  if (!recovery && phase?.state === 'unknown') return 'Publication outcome needs confirmation';
  if (!recovery && phase?.state === 'blocked') return 'Publication needs attention';
  if (receipt.task_observation?.state === 'failed' && !phase) return 'Repair Task failed';
  if (receipt.task_observation?.state === 'cancelled') return 'Repair Task cancelled';
  if (!phase && stopped.has(receipt.task_observation?.state ?? '')) return 'Repair Task needs attention';
  const continuation = confirmedContinuation(receipt);
  if (serverManaged && !continuation) return 'Automatic workflow status needs confirmation';
  if (continuation?.state === 'blocked') return 'Automatic workflow needs attention';
  if (continuation?.state === 'unknown') return 'Automatic workflow outcome needs confirmation';
  if (continuation && continuation.state !== 'complete' && Date.parse(continuation.expires_at) <= Date.now()) return 'Workflow permission has expired; confirm the saved outcome';
  if (ci?.state === 'pending' || continuation?.stage === 'waiting_ci') return 'Waiting for required CI checks';
  if (receipt.merge?.state === 'queued') return 'Waiting in the GitHub merge queue';
  if (receipt.merge?.state === 'waiting') return 'Waiting for GitHub checks before merging';
  if (ci?.state === 'passed') return receipt.delivery_mode === 'auto_merge' ? 'CI passed; preparing automatic merge' : 'CI passed; pull request ready for review';
  if (amendment?.state === 'confirmed' && receipt.delivery_mode === 'auto_merge'
    && continuation?.stage === 'waiting_merge') return 'CI correction published; preparing GitHub merge checks';
  if (recovery && ['queued', 'running'].includes(recovery.state)) return 'Recovering publication of the completed repair';
  if (phase && ['queued', 'running'].includes(phase.state)) return 'Publishing the completed repair';
  if (continuation?.stage === 'waiting_validation' && !phase) return 'Waiting for repository validation';
  if (receipt.delivery_mode === 'auto_merge' && (receipt.fixed || receipt.state === 'pr_ready_unverified')) return 'Checks passed; preparing automatic merge';
  if (receipt.state === 'pr_ready_unverified') return 'Pull request created; checking CI';
  if (receipt.candidate_run_id) return 'Verification scan in progress';
  if (receipt.state === 'rescan_preparing') return 'Checking provider readiness for the verification scan';
  if (receipt.publication || receipt.task_observation?.validated_commit) return receipt.auto_rescan
    ? 'Pull request validated; preparing verification scan'
    : receipt.delivery_mode === 'auto_merge' ? 'Pull request validated; preparing CI and automatic merge' : 'Pull request validated; preparing delivery';
  if (receipt.task_id) return 'Applying the repair, running checks, and opening a pull request';
  if (receipt.state === 'delivery_limit_exceeded') return 'Selected patches exceed the delivery limit';
  return 'Repair prepared';
}
function pullRequestUrl(receipt: SecurityRemediationReceipt): string | undefined {
  const published = receipt.publication ?? receipt.repair_publication;
  const value = published?.url ?? receipt.task_observation?.publication_url;
  if (!value) return;
  try {
    const url = new URL(value);
    if (url.protocol !== 'https:' || url.username || url.password) return;
    if (published?.provider === 'gitlab') {
      // The server verifies the Product-owned instance and native MR identity.
      // Support managed instances with a subpath, without accepting arbitrary URLs.
      if (!url.search && !url.hash && Number.isInteger(published.number) && published.number > 0
        && /^\/(?:[a-zA-Z0-9_.-]+\/){2,}-\/merge_requests\/[1-9][0-9]*$/.test(url.pathname)
        && url.pathname.endsWith(`/merge_requests/${published.number}`)) return url.href;
    } else if (url.hostname === 'github.com' && /^\/[^/]+\/[^/]+\/pull\/\d+\/?$/.test(url.pathname)) return url.href;
  } catch { /* Show only a recognized provider's pull/merge request URL. */ }
}

function remediationState(receipt: SecurityRemediationReceipt, serverManaged: boolean) {
  // A completed developer Task is only one phase. Delivery must be confirmed
  // before the whole remediation is presented as complete.
  const amendment = confirmedPublicationAmendment(receipt);
  const phase = confirmedPublicationPhase(receipt);
  const recovery = confirmedPublicationRefRecovery(receipt);
  if (ciNeedsAttention(receipt)
    || hasPublicationAmendment(receipt) && (!amendment || ['unknown', 'blocked'].includes(amendment.state))
    || 'publication_phase' in receipt && (!phase || !recovery && ['unknown', 'blocked'].includes(phase.state))
    || 'publication_ref_recovery' in receipt && (!recovery || recovery.state === 'unknown')
    || !phase && stopped.has(receipt.task_observation?.state ?? '')
    || stopped.has(receipt.state) || receipt.state === 'findings_remain' || receipt.state === 'delivery_limit_exceeded'
    || stopped.has(receipt.candidate_run_state ?? '') || stopped.has(receipt.rescan_readiness?.state ?? '')) return 'Needs attention';
  if (receipt.merge?.state === 'outcome_unknown' || receipt.merge?.state === 'blocked'
    || serverManaged && (!confirmedContinuation(receipt) || ['blocked', 'unknown'].includes(receipt.continuation!.state))) return 'Needs attention';
  const continuation = confirmedContinuation(receipt);
  if (continuation && continuation.state !== 'complete' && Date.parse(continuation.expires_at) <= Date.now()) return 'Needs attention';
  if (amendment && ['prepared', 'running'].includes(amendment.state)) return 'In progress';
  if (receipt.merge?.state === 'merged') return 'Completed';
  if (receipt.delivery_mode !== 'auto_merge' && confirmedRemediationCi(receipt)?.state === 'passed'
    && (receipt.fixed || receipt.state === 'pr_ready_unverified' && !receipt.auto_rescan)) return 'Ready for review';
  return 'In progress';
}

type RepairScope = readonly [string, string, string, string];
async function currentRepair(scope: RepairScope) {
  const originalFallback = async (historyNotFound = false) => {
    try {
      const original = await getContinuumRemediationStatus(...scope);
      return { receipt: { ...original, retry_allowed: false, retry_blocker: null, ci_repair_available: false },
        attempts: [] as SecurityRemediationAttempt[], historyConfirmed: false };
    } catch (error) {
      // Both native reads must report absence before a new repair is offered.
      if (historyNotFound && (error as { status?: number })?.status === 404) throw error;
      // An unconfirmed history cannot establish that there is no saved repair.
      throw new Error('Saved repair history could not be confirmed');
    }
  };
  let history: SecurityRemediationAttempts;
  try {
    history = await getContinuumRemediationAttempts(...scope);
    const validId = (id: unknown) => id === null || (typeof id === 'string' && id.trim().length > 0);
    if (!history || !Array.isArray(history.attempts) || !validId(history.current_attempt_id)
      || history.attempts.some((attempt, index) => !attempt || !validId(attempt.attempt_id) || typeof attempt.state !== 'string'
        || (attempt.attempt_id === null) !== (index === 0) || attempt.attempt_number !== index + 1
        || typeof attempt.retry_allowed !== 'boolean')
      || new Set(history.attempts.map(attempt => attempt.attempt_id)).size !== history.attempts.length
      || (history.attempts.length ? history.attempts[history.attempts.length - 1].attempt_id !== history.current_attempt_id : history.current_attempt_id !== null)) {
      throw new Error('Repair history was not confirmed');
    }
  } catch (error) {
    return originalFallback((error as { status?: number })?.status === 404);
  }
  try {
    // Resolve the selected attempt first. Its predecessor need not load before
    // the current workflow and board can be shown.
    const receipt = history.current_attempt_id ? await getContinuumRemediationStatus(...scope, history.current_attempt_id)
      : await getContinuumRemediationStatus(...scope);
    if ((receipt.attempt_id ?? null) !== history.current_attempt_id) throw new Error('The repair attempt changed');
    const current = history.attempts.find(attempt => attempt.attempt_id === history.current_attempt_id);
    return { receipt: { ...receipt, retry_allowed: current?.retry_allowed === true, retry_blocker: current?.retry_blocker ?? null, ci_repair_available: current?.ci_repair_available === true },
      attempts: history.attempts, historyConfirmed: true };
  } catch (error) {
    if (history.current_attempt_id) return originalFallback();
    if (!history.attempts.length) throw error;
    throw new Error('Saved repair status could not be confirmed');
  }
}

function RepairHistory({ attempts, currentAttemptId }: { attempts: SecurityRemediationAttempt[]; currentAttemptId?: string | null }) {
  const [openTask, setOpenTask] = useState<string>();
  const earlier = attempts.filter(attempt => attempt.attempt_id !== (currentAttemptId ?? null));
  if (!earlier.length) return null;
  return <details aria-label="Repair attempt history">
    <summary>Earlier repair attempts</summary>
    <ol>{earlier.map(attempt => <li key={attempt.attempt_id ?? 'original'}>
      <p>Attempt {attempt.attempt_number}{attempt.attempt_kind === 'ci_repair' ? ' (CI repair)' : ''}: {attempt.state.replace(/_/g, ' ')}.</p>
      {attempt.error && <p>{attempt.error.message} ({attempt.error.code})</p>}
      {attempt.task_id && <>
        <button type="button" aria-expanded={openTask === attempt.task_id}
          onClick={() => setOpenTask(openTask === attempt.task_id ? undefined : attempt.task_id)}>
          {openTask === attempt.task_id ? 'Hide' : 'View'} attempt {attempt.attempt_number} Task updates
        </button>
        {openTask === attempt.task_id && <TaskEventStream taskId={attempt.task_id} isOpen />}
      </>}
    </li>)}</ol>
  </details>;
}

function Patch({ productId, projectId, result, artifact, patches, findings, productAutoRescan, productDeliveryMode,
  hasSavedRepair, onSavedRepairChange, visible = true, selectionResolved = true, selectionPending = false, findingView = false, automationRevision, automaticStarting }: {
  productId: string; projectId: string; result: SecurityResult; artifact: ContinuumArtifact; patches: ContinuumArtifact[];
  findings?: SecurityFinding[];
  productAutoRescan?: boolean;
  productDeliveryMode?: 'pull_request' | 'auto_merge';
  hasSavedRepair: boolean;
  onSavedRepairChange: (artifactId: string, ids: string[], confirmed: boolean) => void;
  visible?: boolean; selectionResolved?: boolean; selectionPending?: boolean; findingView?: boolean;
  automationRevision?: string; automaticStarting?: boolean;
}) {
  const [context, setContext] = useState<SecurityRemediationContext | null>(null);
  const [receipt, setRetainedReceipt] = useState<SecurityRemediationReceipt | null>(null);
  const serverAttempts = useRef(new Set<string>());
  const setReceipt = useCallback((saved: SecurityRemediationReceipt) => {
    // A missing or unrecognized follow-up field cannot transfer a server-owned
    // attempt back to browser automation. Linked attempts have separate intent.
    if ('continuation' in saved || 'publication_phase' in saved || 'publication_ref_recovery' in saved || hasPublicationAmendment(saved)) {
      serverAttempts.current.add(saved.attempt_id ?? 'original');
    }
    setRetainedReceipt(saved);
  }, []);
  const [attempts, setAttempts] = useState<SecurityRemediationAttempt[]>([]);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [ready, setReady] = useState(false);
  const [watching, setWatching] = useState(false);
  const [error, setError] = useState('');
  const [selectedIds, setSelectedIds] = useState([artifact.artifactId]);
  const alive = useRef(true);
  const action = useRef(false);
  const patch = artifact.body?.patch ?? artifact.body?.remediationProposal;
  const scope = [productId, projectId, result.result_id, artifact.artifactId] as const;
  const autoRescan = receipt ? receipt.auto_rescan === true : (productAutoRescan ?? context?.auto_rescan) === true;
  const deliveryMode = receipt ? receipt.delivery_mode ?? 'pull_request' : productDeliveryMode ?? context?.delivery_mode ?? 'pull_request';
  const serverManaged = Boolean(receipt && serverAttempts.current.has(receipt.attempt_id ?? 'original'));
  const continuation = receipt && confirmedContinuation(receipt);
  const publicationPhase = receipt && confirmedPublicationPhase(receipt);
  const publicationRefRecovery = receipt && confirmedPublicationRefRecovery(receipt);
  const publicationAmendment = receipt && confirmedPublicationAmendment(receipt);
  const currentMerge = receipt && (!hasPublicationAmendment(receipt) || publicationAmendment?.state === 'confirmed') ? receipt.merge : undefined;
  const canRecoverPublicationRef = Boolean(receipt && !hasPublicationAmendment(receipt) && publicationRefRecoveryAvailable(receipt));
  const canRecheckCi = Boolean(receipt && (deliveryMode === 'pull_request' || currentMerge?.state === 'blocked')
    && confirmedRemediationCi(receipt)?.state === 'blocked');
  const canContinueMerge = Boolean(receipt && deliveryMode === 'auto_merge' && (!hasPublicationAmendment(receipt) || canRecheckCi)
    && (!('ci' in receipt) || confirmedRemediationCi(receipt)?.state === 'passed' || canRecheckCi));

  const hasReceipt = Boolean(receipt);
  useEffect(() => {
    if (hasReceipt || !loading) onSavedRepairChange(artifact.artifactId, receipt?.patch_artifact_ids ?? (hasReceipt ? [artifact.artifactId] : []), ready);
  }, [artifact.artifactId, hasReceipt, receipt?.patch_artifact_ids, loading, ready, onSavedRepairChange]);

  useEffect(() => {
    alive.current = true;
    let current = true;
    const defaults = getContinuumRemediationContext(productId, projectId, result.result_id, artifact.artifactId)
      .then(value => {
        if (current) setContext(value);
        return true;
      }, () => false);
    // Saved progress has its own retained settings. A slow defaults lookup must
    // not hide the confirmed current attempt or prevent its Task updates.
    void currentRepair([productId, projectId, result.result_id, artifact.artifactId]).then(saved => {
      if (!current) return;
      setReceipt(saved.receipt); setAttempts(saved.attempts);
      setSelectedIds(saved.receipt.patch_artifact_ids ?? [artifact.artifactId]);
      setReady(saved.historyConfirmed);
      if (!saved.historyConfirmed) setError('Repair history could not be confirmed. Showing the original attempt; refresh before continuing.');
      setLoading(false);
    }, async reason => {
      // Only confirmed absence can use defaults to enable a new repair. Other
      // read failures remain visible even while the defaults request is pending.
      const newRepairReady = reason?.status === 404 && await defaults;
      if (!current) return;
      if (newRepairReady) {
        setReady(true);
      } else {
        setError('Repair settings or saved progress could not be loaded. Refresh this result to try again.');
      }
      setLoading(false);
    });
    return () => { current = false; alive.current = false; };
  }, [productId, projectId, result.result_id, artifact.artifactId, setReceipt, automationRevision]);

  useEffect(() => {
    if (!ready || !receipt?.task_id || busy
      || (serverManaged ? !activeContinuation(receipt) : !watching || finished(receipt))) return;
    let current = true;
    const timer = window.setTimeout(async () => {
      try {
        let saved = await getContinuumRemediationStatus(productId, projectId, result.result_id, artifact.artifactId, receipt.attempt_id);
        if (!current) return;
        // New workflows advance on the server. Retained legacy workflows only
        // advance here after an explicit Continue action; Refresh stays GET-only.
        const serverOwned = serverManaged || 'continuation' in saved;
        if (!serverOwned && saved.auto_rescan && ['awaiting_rescan', 'rescan_preparing'].includes(saved.state) && !saved.candidate_run_id && !finished(saved)) {
          saved = await planContinuumRemediationRescan(productId, projectId, result.result_id, artifact.artifactId, receipt.attempt_id);
          if (!current) return;
          if ('continuation' in saved) { setReceipt(saved); return; }
          saved = await startContinuumRemediationRescan(productId, projectId, result.result_id, artifact.artifactId, receipt.attempt_id);
          if (!current) return;
          const preparing = saved.state === 'rescan_preparing' && Boolean(saved.rescan_readiness?.operation_id)
            && ['accepted', 'running'].includes(saved.rescan_readiness?.state ?? '');
          if (!saved.candidate_run_id && !preparing) throw new Error('Verification scan admission was not confirmed');
        }
        if (!serverOwned && !('continuation' in saved) && saved.delivery_mode === 'auto_merge' && (saved.fixed || saved.state === 'pr_ready_unverified') && !finished(saved)) {
          saved = await mergeContinuumRemediation(productId, projectId, result.result_id, artifact.artifactId, receipt.attempt_id);
          if (!current) return;
        }
        // Keep the watch scheduled even when the transport returns the same
        // retained object for an unchanged pending operation.
        setReceipt({ ...saved });
        if (finished(saved)) setWatching(false);
      } catch {
        if (!current) return;
        setWatching(false);
        if (serverManaged) setReady(false);
        setError('Repair progress could not be confirmed. Refresh the saved status before continuing; the original repair and scan are retained.');
      }
    }, 5000);
    return () => { current = false; window.clearTimeout(timer); };
  }, [productId, projectId, result.result_id, artifact.artifactId, watching, receipt, busy, ready, serverManaged, setReceipt]);

  if (!patch) return null;
  async function submitPrepared(prepared: SecurityRemediationReceipt) {
    let saved = prepared;
    setReceipt(saved);
    if (saved.state === 'delivery_limit_exceeded') {
      throw new Error('The selected fixes exceed the repair input limit');
    }
    if (!saved.task_id) {
      saved = await uploadContinuumPatchArtifacts(...scope, saved);
      if (!alive.current) return;
      setReceipt(saved);
      if (['awaiting_artifacts', 'awaiting_board', 'delivery_limit_exceeded'].includes(saved.state)) {
        throw new Error('Repair inputs are not ready');
      }
      const task = await startContinuumRemediationTask(saved);
      if (!alive.current) return;
      saved = await verifyContinuumRemediation(...scope, task.task_id, undefined, saved.attempt_id);
      if (!alive.current) return;
    }
    setReceipt(saved); setWatching(!finished(saved));
  }
  async function handoff() {
    if (!ready || action.current) return;
    action.current = true;
    setBusy(true); setError('');
    try {
      const inputs = receipt?.task_request.inputs as { repository_binding?: string } | undefined;
      const criteria = receipt ? receipt.task_request.acceptance_criteria as string[] | undefined : context?.acceptance_criteria;
      const alias = receipt ? inputs?.repository_binding : context?.repository_alias;
      if (!alias || !criteria?.length) throw new Error('Saved repair settings are unavailable');
      const saved = await prepareContinuumRemediation(...scope, alias, criteria, undefined,
        receipt ? receipt.patch_artifact_ids ?? [artifact.artifactId] : selectedIds,
        receipt ? receipt.review_constraints ?? [] : context?.review_constraints,
        autoRescan, deliveryMode, receipt ? receipt.task_board_enabled : true, undefined, receipt?.attempt_id);
      if (!alive.current) return;
      setReceipt(saved);
      if (saved.state === 'delivery_limit_exceeded') {
        setError('The selected fixes exceed the repair input limit. The proposals and review remain retained.');
        return;
      }
      await submitPrepared(saved);
    } catch {
      if (alive.current) setError('Repair was not confirmed. Continue the same repair to recover its retained request.');
    } finally { action.current = false; if (alive.current) setBusy(false); }
  }
  async function continuePublication() {
    if (action.current || !ready || !receipt || hasPublicationAmendment(receipt)
      || (!canRecoverPublicationRef && !(receipt.publication_recovery_available === true && !receipt.publication_phase))) return;
    action.current = true; setBusy(true); setError('');
    try {
      const saved = await continueContinuumPublication(...scope, receipt.attempt_id);
      if (!alive.current) return;
      if ((saved.attempt_id ?? null) !== (receipt.attempt_id ?? null) || !confirmedPublicationPhase(saved) || !confirmedContinuation(saved)
        || (canRecoverPublicationRef && (!confirmedPublicationRefRecovery(saved) || saved.task_id !== receipt.task_id
          || saved.publication_phase?.operation_id !== receipt.publication_phase?.operation_id))) throw new Error('Publication was not confirmed');
      setReceipt(saved);
    } catch {
      if (alive.current) {
        setReady(false); setWatching(false);
        setError('Publication admission could not be confirmed. Refresh saved progress before continuing.');
      }
    } finally { action.current = false; if (alive.current) setBusy(false); }
  }
  async function retry(ciRepair = false) {
    if (action.current || !ready || !receipt?.task_id || hasPublicationAmendment(receipt)
      || (ciRepair ? receipt.ci_repair_available !== true || !receipt.publication : receipt.retry_allowed !== true)) return;
    action.current = true; setBusy(true); setError(''); setWatching(false);
    const predecessor = receipt;
    try {
      const saved = ciRepair
        ? await repairContinuumCi(...scope, predecessor.task_id!, predecessor.publication!.head_revision,
          'Reproduce and correct the failed repository CI, preserving the existing fixes, findings and all required checks.')
        : await retryContinuumRemediation(...scope, predecessor.task_id!,
          'Continue the repair with a task board using the retained scan evidence.');
      if (!alive.current) return;
      setAttempts(previous => {
        if (previous.some(item => item.attempt_id === (predecessor.attempt_id ?? null))) return previous;
        return [...previous, { attempt_id: predecessor.attempt_id ?? null, attempt_number: predecessor.attempt_number ?? 1,
          predecessor_task_id: predecessor.predecessor_task_id ?? null, task_id: predecessor.task_id,
          state: predecessor.task_observation?.state ?? predecessor.state, error: predecessor.task_observation?.error,
          retry_allowed: false, retry_blocker: null }];
      });
      await submitPrepared(saved);
    } catch {
      if (alive.current) setError('Retry was not fully confirmed. Refresh repair status or continue the retained attempt; no new initial scan is needed.');
    } finally { action.current = false; if (alive.current) setBusy(false); }
  }
  async function refresh() {
    if (action.current) return;
    action.current = true;
    setBusy(true); setError('');
    try {
      const { receipt: saved, attempts: history, historyConfirmed } = await currentRepair(scope);
      if (!alive.current) return;
      if (!historyConfirmed) {
        setReady(false);
        throw new Error('Repair history was not confirmed');
      }
      setReceipt(saved); setAttempts(history);
      setReady(true);
      setSelectedIds(saved.patch_artifact_ids ?? [artifact.artifactId]);
      setWatching(!finished(saved));
    } catch {
      if (alive.current) {
        setReady(false);
        setWatching(false);
        setError('Saved repair progress could not be read. No new scan was requested.');
      }
    } finally { action.current = false; if (alive.current) setBusy(false); }
  }
  async function continueMerge() {
    if (action.current || !ready || !canContinueMerge || (serverManaged && !continuation)) return;
    action.current = true;
    setBusy(true); setError('');
    try {
      const saved = await mergeContinuumRemediation(...scope, receipt?.attempt_id);
      if (!alive.current) return;
      setReceipt(saved); setWatching(!finished(saved));
    } catch { if (alive.current) setError('Automatic merge could not be confirmed. The saved PR and merge request are retained.'); }
    finally { action.current = false; if (alive.current) setBusy(false); }
  }
  const criteria = receipt ? receipt.task_request.acceptance_criteria as string[] | undefined : context?.acceptance_criteria;
  const constraints = receipt ? receipt.review_constraints ?? [] : context?.review_constraints;
  const prUrl = receipt && pullRequestUrl(receipt);
  const published = receipt?.publication ?? receipt?.repair_publication;
  const target = receipt ? receipt.continuum_target_detail : context?.continuum_target_detail;
  const repairChoices = <>
    {!loading && <p>Delivery: {deliveryMode === 'auto_merge' ? 'Automatically merge this Task’s pull request after CI passes.' : 'Create a PR for review.'}</p>}
    {!loading && target && <SecurityContinuumSource branch={target.selector.record_revision}
      sourceCommit={target.source_ref.record_revision} targetBranch={target.selector.record_revision} />}
    {!loading && <p>{autoRescan
      ? 'Verification rescan selected: this repair includes one additional paid scan under the Product’s existing limits. ADP scans the published PR commit for this verification.'
      : deliveryMode === 'auto_merge'
        ? 'Verification rescan not selected: The same ADP Task fixes and reviews the changes; required CI checks gate its automatic merge. No further Continuum scan will run.'
        : 'Verification rescan not selected: ADP will open a pull request after repository checks pass. No further Continuum scan will run.'}
      {' '}Change the default for new repairs in this Product’s Security settings. {deliveryMode === 'auto_merge' ? 'A failed CI check keeps the PR open. GitHub’s required approvals still apply.' : 'Review and merge the pull request through the repository’s usual process.'}</p>}
  </>;
  const handoffAction = !serverManaged && (!receipt?.task_id || (!watching && !finished(receipt))) && <button type="button" className="product-primary"
      disabled={busy || loading || automaticStarting || !ready || !receipt && !selectionResolved || receipt?.state === 'delivery_limit_exceeded' || (!receipt && deliveryMode === 'auto_merge' && !context?.auto_merge_allowed)} onClick={() => void handoff()}>
      {receipt ? (autoRescan ? 'Continue repair and verification' : 'Continue repair') : 'Apply remediation with ADP'}
    </button>;
  return <article className="security-remediation" hidden={!visible}>
    <div className="security-panel-heading"><h4>{findingView ? 'Remediation' : `${receipt ? 'Saved repair' : 'Proposed fix'} for issue ${artifact.issue_id}`}</h4>
      <SecurityBadge value={loading ? 'Loading' : !ready ? 'Status unavailable' : receipt ? remediationState(receipt, serverManaged) : !selectionResolved ? selectionPending ? 'Checking repairs' : 'Status unavailable' : 'Not started'} /></div>
    {loading && <p role="status">Loading saved repair settings…</p>}
    {!loading && !receipt && !selectionResolved && <p role={selectionPending ? 'status' : 'alert'}>{selectionPending
      ? 'Checking whether these fixes already belong to a saved repair…'
      : 'Other repair history could not be confirmed. Refresh findings before starting a new repair.'}</p>}
    {receipt && <div>
      <p role="status">{progress(receipt, serverManaged)}</p>
      {receipt.attempt_kind === 'ci_repair' && <p>{receipt.task_observation?.state === 'completed'
        ? 'CI repair completed for the existing PR/MR. Current CI status is shown below.'
        : 'CI repair: ADP is continuing the saved fixes for the existing PR/MR. Fresh validation is required.'}</p>}
      {receipt.ci_repair_available && <button type="button" disabled={busy || !ready} onClick={() => void retry(true)}>Repair CI with ADP</button>}
      {prUrl ? <div className="security-remediation-link"><a href={prUrl} target="_blank" rel="noopener noreferrer">Open {published?.provider === 'gitlab' ? 'merge request' : 'pull request'}{published?.number ? ` ${published.provider === 'gitlab' ? '!' : '#'}${published.number}` : ''}<span aria-hidden="true"> ↗</span></a>
        <span>{currentMerge?.state === 'merged' ? 'Merged' : confirmedRemediationCi(receipt)?.state === 'blocked' ? 'Created · CI needs attention' : 'Created'}</span></div>
        : <p className="product-muted">{receipt.publication ? 'PR/MR link could not be confirmed.' : 'A PR/MR has not been confirmed yet.'}</p>}
      <dl className="security-remediation-stages" aria-label="Remediation stages">
        <div><dt>Code fix</dt><dd>{receipt.task_observation?.state === 'completed' ? 'Completed' : receipt.task_observation?.state?.replace(/_/g, ' ') ?? (receipt.task_id ? 'In progress' : 'Not started')}</dd></div>
        <div><dt>Validation</dt><dd>{receipt.publication?.validation_status === 'passed' ? hasPublicationAmendment(receipt) ? 'Passed for original fix' : 'Passed' : 'Not yet confirmed'}</dd></div>
        <div><dt>CI</dt><dd>{confirmedRemediationCi(receipt)?.state === 'passed' ? 'Passed' : confirmedRemediationCi(receipt)?.state === 'blocked' ? 'Needs attention' : confirmedRemediationCi(receipt)?.state === 'pending' ? 'In progress' : 'Not yet confirmed'}</dd></div>
        <div><dt>{deliveryMode === 'auto_merge' ? 'Automatic merge' : 'Review'}</dt><dd>{currentMerge?.state === 'merged' ? 'Completed' : deliveryMode !== 'auto_merge' ? 'Repository review' : currentMerge?.state === 'blocked' || confirmedRemediationCi(receipt)?.state === 'blocked' ? 'Blocked' : 'Pending'}</dd></div>
      </dl>
      {selectedIds.length > 1 && <p className="product-muted">This repair includes {selectedIds.length} selected fixes in the same PR/MR.</p>}
      <SecurityContinuumCi receipt={receipt} />
      {receipt.task_id && <TaskEventStream taskId={receipt.task_id} isOpen={visible} presentation="timeline" onTerminal={() => void refresh()} />}
      <details className="security-remediation-details"><summary>Workflow details and actions</summary>
      {serverManaged && !continuation && <p role="alert">Automatic workflow status could not be confirmed. Refresh the saved status before taking further action.</p>}
      {ready && continuation && activeContinuation(receipt) && Date.parse(continuation.expires_at) > Date.now() && !finished(receipt)
        && <p>You can leave this page. ADP continues the saved workflow and records its progress.</p>}
      {!publicationPhase && receipt.task_observation?.state === 'failed' && receipt.task_observation.error && <p role="alert">
        {receipt.task_observation.error.message} ({receipt.task_observation.error.code})
        {' '}This Task has stopped; continuing this saved repair cannot restart it.
      </p>}
      {publicationPhase && <details aria-label="Publication recovery"><summary>PR/MR recovery details</summary>
        <p>Completed fixes and {publicationPhase.retained_check_count} passing checks are retained from {publicationPhase.retained_validation_count} validation runs.</p>
        <p>{['unknown', 'blocked'].includes(publicationPhase.state)
          ? 'The original publication attempt stopped. Its outcome and response remain recorded.'
          : publicationPhase.state === 'confirmed'
            ? 'The completed repair was published. Verification and delivery use your saved choices.'
            : 'ADP is publishing the completed fixes using the retained checks.'}</p>
        {publicationPhase.diagnostic && <p>Publication response: {publicationPhase.diagnostic.stage.replace(/_/g, ' ')}; {publicationPhase.diagnostic.category.replace(/_/g, ' ')}{publicationPhase.diagnostic.http_status ? ` (HTTP ${publicationPhase.diagnostic.http_status})` : ''}.</p>}
      </details>}
      {publicationRefRecovery && <section aria-label="Publication recovery attempt">
        <h6>Publication recovery attempt</h6>
        <p>{publicationRefRecovery.state === 'queued' ? 'Recovery is queued.'
          : publicationRefRecovery.state === 'running' ? 'Recovery is publishing the completed fixes.'
            : publicationRefRecovery.state === 'confirmed' ? 'Recovery confirmed publication.'
              : 'Recovery stopped with an unconfirmed outcome. Refresh to view its saved progress.'}</p>
        {publicationRefRecovery.diagnostic && <p>Recovery response: {publicationRefRecovery.diagnostic.stage.replace(/_/g, ' ')}; {publicationRefRecovery.diagnostic.category.replace(/_/g, ' ')}{publicationRefRecovery.diagnostic.http_status ? ` (HTTP ${publicationRefRecovery.diagnostic.http_status})` : ''}.</p>}
      </section>}
      <SecurityContinuumAmendment receipt={receipt} />
      {hasPublicationAmendment(receipt) && receipt.publication?.validation_status === 'passed' && <p>Repository checks passed for the original repair revision. CI for the corrected PR/MR revision is tracked separately.</p>}
      {canRecoverPublicationRef && <>
        <p>The saved fix and passing checks are available for one publication recovery.</p>
        <button type="button" disabled={busy || !ready} onClick={() => void continuePublication()}>Recover publication</button>
      </>}
      {!hasPublicationAmendment(receipt) && receipt.publication_recovery_available && !receipt.publication_phase && <>
        <p>The completed fixes and passing checks can be reused to finish publication.</p>
        <button type="button" disabled={busy || !ready} onClick={() => void continuePublication()}>Continue publication</button>
      </>}
      {!hasPublicationAmendment(receipt) && !receipt.publication_recovery_available && !receipt.publication_phase && receipt.retry_allowed === true && receipt.task_id && <>
        <p>Retry repair starts a linked attempt using the same findings and saved repair settings. It does not request another initial scan.</p>
        <button type="button" disabled={busy || !ready} onClick={() => void retry()}>Retry repair</button>
      </>}
      {!receipt.publication_phase && !receipt.publication_recovery_available && receipt.retry_allowed === false && receipt.retry_blocker && ['failed', 'cancelled'].includes(receipt.task_observation?.state ?? receipt.state)
        && <p>Retry unavailable: {receipt.retry_blocker.message}</p>}
      <button type="button" disabled={busy} onClick={() => void refresh()}>Refresh repair status</button>
      {receipt.fixed && <p>Verified in revision {receipt.verified_revision}. Merge and deployment status are tracked separately.</p>}
      {receipt.state === 'findings_remain' && <p>The complete verification scan still reports findings. Review its results before treating this repair as complete.</p>}
      {receipt.state === 'pr_ready_unverified' && <p>{!receipt.auto_rescan
        ? 'No Continuum verification rescan was requested. The repair and CI results do not replace or change the original scan findings.'
        : hasPublicationAmendment(receipt) ? 'No verification rescan was requested; the vulnerabilities remain unverified.'
        : 'Repository checks passed. No verification rescan was requested; the vulnerabilities remain unverified.'}</p>}
      {currentMerge?.reason_codes.length ? <p>Merge: {currentMerge.reason_codes.map(reason => reason.replace(/_/g, ' ')).join(', ')}.</p> : null}
      {canRecheckCi && <button type="button" disabled={busy || !ready || (serverManaged && !continuation)}
        onClick={() => void (deliveryMode === 'pull_request' ? refresh() : continueMerge())}>Recheck CI</button>}
      {canContinueMerge && !canRecheckCi && receipt.merge && ['blocked', 'outcome_unknown'].includes(receipt.merge.state) && <button type="button" disabled={busy || !ready || (serverManaged && !continuation)}
        onClick={() => void continueMerge()}>{receipt.merge.state === 'outcome_unknown' ? 'Reconcile merge outcome' : 'Continue automatic merge'}</button>}
      {currentMerge?.state === 'merged' && currentMerge.merge_commit && <p>Merged commit: {currentMerge.merge_commit}. Deployment status is tracked separately.</p>}
      <details><summary>Repair references</summary><p>State: {receipt.state}. Task: {receipt.task_id ?? 'not submitted'}.</p>
        {receipt.attempt_number && receipt.attempt_number > 1 && <p>Repair attempt {receipt.attempt_number}. Earlier attempts are retained below.</p>}
        {continuation?.reason_code && <p>Workflow: {continuation.reason_code.replace(/_/g, ' ')}.</p>}
        {publicationPhase && <p>Publication operation: {publicationPhase.operation_id}. State: {publicationPhase.state}. Original Task: {receipt.task_observation?.state}.</p>}
        {publicationRefRecovery && <p>Publication recovery operation: {publicationRefRecovery.operation_id}. State: {publicationRefRecovery.state}.</p>}
        {receipt.candidate_run_id && <p>Verification run: {receipt.candidate_run_id}. State: {receipt.candidate_run_state ?? 'pending'}.</p>}
        {receipt.candidate_result_id && <p>Verification result: {receipt.candidate_result_id}.</p>}
      </details>
      </details>
    </div>}
    {receipt && handoffAction}
    <details className="security-repair-settings" open={!receipt && !loading && selectionResolved && !(hasSavedRepair && ready)}>
      <summary>{receipt ? 'Repair settings and selected patches' : 'Review and start this repair'}</summary>
      {!receipt && !loading && <p>{selectedIds.length} {selectedIds.length === 1 ? 'fix' : 'fixes'} selected · {deliveryMode === 'auto_merge' ? 'Automatic merge after CI' : 'PR/MR for review'} · Verification rescan {autoRescan ? 'on' : 'off'}</p>}
      {receipt && repairChoices}
      <details><summary>Review patch</summary><pre style={{ overflow: 'auto', maxHeight: '24rem' }}>{patch.patch}</pre></details>
      <button type="button" onClick={() => {
        const url = URL.createObjectURL(new Blob([patch.patch], { type: 'text/plain' }));
        const link = document.createElement('a'); link.href = url; link.download = `continuum-${artifact.artifactId}.patch`; link.click(); URL.revokeObjectURL(url);
      }}>Download patch</button>
      {patches.some(item => item.issue_id !== artifact.issue_id) && <details>
        <summary>Other fixes from this scan ({selectedIds.filter(id => id !== artifact.artifactId).length} selected)</summary>
        <fieldset disabled={busy || loading || Boolean(receipt)}>
        <legend>Include other fixes from this scan</legend>
        <p>The selected fixes are delivered together in one validated change. Review each selected patch before starting.</p>
        {patches.filter(item => item.issue_id !== artifact.issue_id).map(item => {
          const related = findings?.find(finding => finding.continuum?.issue_id === item.issue_id);
          const number = patches.indexOf(item) + 1;
          return <label className="security-fix-choice" key={item.artifactId}>
          <input type="checkbox" checked={selectedIds.includes(item.artifactId)} onChange={event => setSelectedIds(current =>
            event.target.checked ? [...current.filter(id => patches.find(candidate => candidate.artifactId === id)?.issue_id !== item.issue_id), item.artifactId]
              : current.filter(id => id !== item.artifactId))} />
          <span><strong>Fix {number}{related ? `: ${related.claim}` : ''}</strong>
            {related && <small>{related.provider_severity} · {related.locations.map(securityLocationLabel).join(', ') || 'See finding evidence'}</small>}
          </span>
        </label>; })}
      </fieldset></details>}
      {context && <p>Repository: {context.repository.repository}. Repairs use this Product’s saved validation checks and repository connection.</p>}
      {!receipt && deliveryMode === 'auto_merge' && context && !context.auto_merge_allowed && <p role="alert">Automatic merge is not enabled in this repository’s ADP policy. Choose Create a PR or have the repository owner enable it.</p>}
      {Boolean(criteria?.length) && <details><summary>Required validation</summary><ul>{criteria?.map((item, index) => <li key={index}>{item}</li>)}</ul></details>}
      {Boolean(constraints?.length) && <details><summary>Retained review constraints</summary>
        <ul>{constraints?.map((constraint, index) => <li key={index}>{constraint}</li>)}</ul>
      </details>}
      {!receipt && <details><summary>Delivery and verification settings</summary>{repairChoices}</details>}
      {!receipt && handoffAction}
      <details><summary>Patch references</summary><ul>{patches.filter(item => selectedIds.includes(item.artifactId)).map(item =>
        <li key={item.artifactId}>Fix {patches.indexOf(item) + 1}: patch {item.artifactId}; issue {item.issue_id}</li>)}</ul></details>
    </details>
    {receipt && <RepairHistory attempts={attempts} currentAttemptId={receipt.attempt_id} />}
    {error && <p role="alert">{error}</p>}
  </article>;
}

export default function SecurityContinuumResults(props: { productId: string; projectId: string; result: SecurityResult; finding?: SecurityFinding; findings?: SecurityFinding[]; productAutoRescan?: boolean; productDeliveryMode?: 'pull_request' | 'auto_merge'; automationRevision?: string; automaticStarting?: boolean }) {
  const [savedRepairs, setSavedRepairs] = useState<Record<string, { ids: string[]; confirmed: boolean }>>({});
  const scopeKey = `${props.productId}:${props.projectId}:${props.result.result_id}`;
  const onSavedRepairChange = useCallback((artifactId: string, ids: string[], confirmed: boolean) => {
    const key = `${scopeKey}:${artifactId}`;
    setSavedRepairs(current => JSON.stringify(current[key]) === JSON.stringify({ ids, confirmed }) ? current : { ...current, [key]: { ids, confirmed } });
  }, [scopeKey]);
  const continuum = props.result.continuum;
  if (!continuum) return null;
  const patches = continuum.artifacts.filter(item => ['PATCH', 'REMEDIATION_PROPOSAL'].includes(item.artifactType));
  const isSaved = (artifact: ContinuumArtifact) => Boolean(savedRepairs[`${scopeKey}:${artifact.artifactId}`]?.ids.length);
  const hasSavedRepair = patches.some(isSaved);
  // Stable keys retain each repair's actions and event stream when saved work
  // moves ahead of unused proposals. DOM and reading order stay aligned.
  const orderedPatches = [...patches].sort((left, right) => Number(isSaved(right)) - Number(isSaved(left)));
  const issue = props.finding?.continuum?.issue_id;
  const matches = (id: string) => patches.some(patch => patch.artifactId === id && patch.issue_id === issue);
  const savedForFinding = patches.filter(patch => savedRepairs[`${scopeKey}:${patch.artifactId}`]?.ids.some(matches));
  const selectionResolved = !props.finding || patches.every(patch => savedRepairs[`${scopeKey}:${patch.artifactId}`]?.confirmed);
  const selectionPending = patches.some(patch => !savedRepairs[`${scopeKey}:${patch.artifactId}`]);
  return <section aria-label="Continuum remediation">
    {!props.finding && <h4>Vulnerability remediation</h4>}
    {props.finding && !patches.some(patch => patch.issue_id === issue) && <><h4>Remediation</h4><p>No automated fix is available for this finding. Review the recommended mitigation above.</p></>}
    {orderedPatches.map(artifact => <Patch key={`${scopeKey}:${artifact.artifactId}`} {...props} artifact={artifact} patches={patches}
      visible={!props.finding || (savedForFinding.length ? savedForFinding.includes(artifact) : artifact.issue_id === issue)}
      findingView={Boolean(props.finding)} selectionResolved={selectionResolved} selectionPending={selectionPending}
      hasSavedRepair={hasSavedRepair} onSavedRepairChange={onSavedRepairChange} />)}
  </section>;
}
