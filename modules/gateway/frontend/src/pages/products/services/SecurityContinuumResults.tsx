import { useEffect, useRef, useState } from 'react';
import { TaskEventStream } from '@/components/TaskEventStream';
import { getContinuumRemediationContext, getContinuumRemediationStatus, planContinuumRemediationRescan,
  prepareContinuumRemediation, startContinuumRemediationRescan, startContinuumRemediationTask,
  verifyContinuumRemediation, uploadContinuumPatchArtifacts, mergeContinuumRemediation,
  type SecurityResult, type SecurityRemediationReceipt, type SecurityRemediationContext, type ContinuumArtifact } from '@/services/l5Services';

const stopped = new Set(['failed', 'partial', 'cancelled', 'blocked', 'expired', 'outcome_unknown']);
function finished(receipt: SecurityRemediationReceipt) {
  if (receipt.merge && ['merged', 'blocked', 'outcome_unknown'].includes(receipt.merge.state)) return true;
  return (receipt.delivery_mode !== 'auto_merge' && (receipt.fixed || (receipt.state === 'pr_ready_unverified' && !receipt.auto_rescan)))
    || receipt.state === 'findings_remain' || stopped.has(receipt.state)
    || stopped.has(receipt.task_observation?.state ?? '') || stopped.has(receipt.candidate_run_state ?? '')
    || stopped.has(receipt.rescan_readiness?.state ?? '');
}
function progress(receipt: SecurityRemediationReceipt) {
  if (receipt.merge?.state === 'merged') return receipt.fixed ? 'Merged; fix verified in the scanned revision' : 'Merged; security verification pending';
  if (receipt.merge?.state === 'queued') return 'Waiting in the GitHub merge queue';
  if (receipt.merge?.state === 'outcome_unknown') return 'Merge outcome needs confirmation';
  if (receipt.merge?.state === 'blocked') return 'Automatic merge needs attention';
  if (receipt.merge?.state === 'waiting') return 'Waiting for GitHub checks before merging';
  if (receipt.delivery_mode === 'auto_merge' && (receipt.fixed || receipt.state === 'pr_ready_unverified')) return 'Checks passed; preparing automatic merge';
  if (receipt.fixed) return 'Fix verified by a complete scan';
  if (receipt.state === 'findings_remain') return 'Verification scan completed; findings remain';
  if (stopped.has(receipt.candidate_run_state ?? '')) return 'Verification scan needs attention';
  if (stopped.has(receipt.rescan_readiness?.state ?? '')) return 'Provider readiness check needs attention';
  if (receipt.task_observation?.state === 'failed') return 'Repair Task failed';
  if (receipt.task_observation?.state === 'cancelled') return 'Repair Task cancelled';
  if (stopped.has(receipt.task_observation?.state ?? '')) return 'Repair Task needs attention';
  if (receipt.state === 'pr_ready_unverified') return 'Pull request ready; security verification pending';
  if (receipt.candidate_run_id) return 'Verification scan in progress';
  if (receipt.state === 'rescan_preparing') return 'Checking provider readiness for the verification scan';
  if (receipt.publication || receipt.task_observation?.validated_commit) return 'Pull request validated; preparing verification scan';
  if (receipt.task_id) return 'Applying the repair, running checks, and opening a pull request';
  if (receipt.state === 'delivery_limit_exceeded') return 'Selected patches exceed the delivery limit';
  return 'Repair prepared';
}
function pullRequestUrl(receipt: SecurityRemediationReceipt): string | undefined {
  const value = receipt.publication?.url ?? receipt.task_observation?.publication_url;
  if (!value) return;
  try {
    const url = new URL(value);
    if (url.protocol === 'https:' && url.hostname === 'github.com' && !url.username && !url.password
      && /^\/[^/]+\/[^/]+\/pull\/\d+\/?$/.test(url.pathname)) return url.href;
  } catch { /* Show a link only for an actual GitHub pull request URL. */ }
}

function Patch({ productId, projectId, result, artifact, patches, productAutoRescan, productDeliveryMode }: {
  productId: string; projectId: string; result: SecurityResult; artifact: ContinuumArtifact; patches: ContinuumArtifact[];
  productAutoRescan?: boolean;
  productDeliveryMode?: 'pull_request' | 'auto_merge';
}) {
  const [context, setContext] = useState<SecurityRemediationContext | null>(null);
  const [receipt, setReceipt] = useState<SecurityRemediationReceipt | null>(null);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [ready, setReady] = useState(false);
  const [watching, setWatching] = useState(false);
  const [error, setError] = useState('');
  const [selectedIds, setSelectedIds] = useState([artifact.artifactId]);
  const alive = useRef(true);
  const patch = artifact.body?.patch ?? artifact.body?.remediationProposal;
  const scope = [productId, projectId, result.result_id, artifact.artifactId] as const;
  const autoRescan = receipt ? receipt.auto_rescan === true : (productAutoRescan ?? context?.auto_rescan) === true;
  const deliveryMode = receipt ? receipt.delivery_mode ?? 'pull_request' : productDeliveryMode ?? context?.delivery_mode ?? 'pull_request';

  useEffect(() => {
    alive.current = true;
    let current = true;
    void Promise.allSettled([
      getContinuumRemediationContext(productId, projectId, result.result_id, artifact.artifactId),
      getContinuumRemediationStatus(productId, projectId, result.result_id, artifact.artifactId),
    ]).then(([defaults, saved]) => {
      if (!current) return;
      if (defaults.status === 'fulfilled') setContext(defaults.value);
      if (saved.status === 'fulfilled') {
        setReceipt(saved.value);
        setSelectedIds(saved.value.patch_artifact_ids ?? [artifact.artifactId]);
        setReady(true);
      } else if (saved.reason?.status === 404 && defaults.status === 'fulfilled') {
        setReady(true);
      } else {
        setError('Repair settings or saved progress could not be loaded. Refresh this result to try again.');
      }
      setLoading(false);
    });
    return () => { current = false; alive.current = false; };
  }, [productId, projectId, result.result_id, artifact.artifactId]);

  useEffect(() => {
    if (!watching || !receipt?.task_id || busy || finished(receipt)) return;
    let current = true;
    const timer = window.setTimeout(async () => {
      try {
        let saved = await getContinuumRemediationStatus(productId, projectId, result.result_id, artifact.artifactId);
        if (!current) return;
        // This is continuation of the persisted repair/rescan intent. The
        // manual Refresh action below performs only a status read.
        if (saved.auto_rescan && ['awaiting_rescan', 'rescan_preparing'].includes(saved.state) && !saved.candidate_run_id && !finished(saved)) {
          saved = await planContinuumRemediationRescan(productId, projectId, result.result_id, artifact.artifactId);
          if (!current) return;
          saved = await startContinuumRemediationRescan(productId, projectId, result.result_id, artifact.artifactId);
          if (!current) return;
          const preparing = saved.state === 'rescan_preparing' && Boolean(saved.rescan_readiness?.operation_id)
            && ['accepted', 'running'].includes(saved.rescan_readiness?.state ?? '');
          if (!saved.candidate_run_id && !preparing) throw new Error('Verification scan admission was not confirmed');
        }
        if (saved.delivery_mode === 'auto_merge' && (saved.fixed || saved.state === 'pr_ready_unverified') && !finished(saved)) {
          saved = await mergeContinuumRemediation(productId, projectId, result.result_id, artifact.artifactId);
          if (!current) return;
        }
        // Keep the watch scheduled even when the transport returns the same
        // retained object for an unchanged pending operation.
        setReceipt({ ...saved });
        if (finished(saved)) setWatching(false);
      } catch {
        if (!current) return;
        setWatching(false);
        setError('Repair progress could not be confirmed. Refresh the saved status before continuing; the original repair and scan are retained.');
      }
    }, 5000);
    return () => { current = false; window.clearTimeout(timer); };
  }, [productId, projectId, result.result_id, artifact.artifactId, watching, receipt, busy]);

  if (!patch) return null;
  async function handoff() {
    if (!ready || busy) return;
    setBusy(true); setError('');
    try {
      const inputs = receipt?.task_request.inputs as { repository_binding?: string } | undefined;
      const criteria = receipt ? receipt.task_request.acceptance_criteria as string[] | undefined : context?.acceptance_criteria;
      const alias = receipt ? inputs?.repository_binding : context?.repository_alias;
      if (!alias || !criteria?.length) throw new Error('Saved repair settings are unavailable');
      let saved = await prepareContinuumRemediation(...scope, alias, criteria, undefined, selectedIds,
        receipt ? receipt.review_constraints ?? [] : context?.review_constraints,
        autoRescan, deliveryMode, receipt ? receipt.task_board_enabled : true);
      if (!alive.current) return;
      setReceipt(saved);
      if (saved.state === 'delivery_limit_exceeded') {
        setError('The selected fixes exceed the repair input limit. The proposals and review remain retained.');
        return;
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
        saved = await verifyContinuumRemediation(...scope, task.task_id);
        if (!alive.current) return;
      }
      setReceipt(saved);
      setWatching(!finished(saved));
    } catch {
      if (alive.current) setError('Repair was not confirmed. Continue the same repair to recover its retained request.');
    } finally { if (alive.current) setBusy(false); }
  }
  async function refresh() {
    setBusy(true); setError('');
    try {
      const saved = await getContinuumRemediationStatus(...scope);
      if (!alive.current) return;
      setReceipt(saved);
      if (finished(saved)) setWatching(false);
    } catch {
      if (alive.current) setError('Saved repair progress could not be read. No new scan was requested.');
    } finally { if (alive.current) setBusy(false); }
  }
  async function continueMerge() {
    if (busy) return;
    setBusy(true); setError('');
    try {
      const saved = await mergeContinuumRemediation(...scope);
      if (!alive.current) return;
      setReceipt(saved); setWatching(!finished(saved));
    } catch { if (alive.current) setError('Automatic merge could not be confirmed. The saved PR and merge request are retained.'); }
    finally { if (alive.current) setBusy(false); }
  }
  const criteria = receipt ? receipt.task_request.acceptance_criteria as string[] | undefined : context?.acceptance_criteria;
  const constraints = receipt ? receipt.review_constraints ?? [] : context?.review_constraints;
  const prUrl = receipt && pullRequestUrl(receipt);
  return <article className="security-panel"><h5>Proposed fix for issue {artifact.issue_id}</h5>
    <details><summary>Review patch</summary><pre style={{ overflow: 'auto', maxHeight: '24rem' }}>{patch.patch}</pre></details>
    <button type="button" onClick={() => {
      const url = URL.createObjectURL(new Blob([patch.patch], { type: 'text/plain' }));
      const link = document.createElement('a'); link.href = url; link.download = `continuum-${artifact.artifactId}.patch`; link.click(); URL.revokeObjectURL(url);
    }}>Download patch</button>
    {patches.some(item => item.issue_id !== artifact.issue_id) && <fieldset disabled={busy || loading || Boolean(receipt)}>
      <legend>Include other fixes from this scan</legend>
      <p>The selected fixes are delivered together in one validated change. Review each selected patch before starting.</p>
      {patches.filter(item => item.issue_id !== artifact.issue_id).map(item => <label key={item.artifactId}>
        <input type="checkbox" checked={selectedIds.includes(item.artifactId)} onChange={event => setSelectedIds(current =>
          event.target.checked ? [...current.filter(id => patches.find(candidate => candidate.artifactId === id)?.issue_id !== item.issue_id), item.artifactId]
            : current.filter(id => id !== item.artifactId))} />
        Include patch {item.artifactId} for issue {item.issue_id}
      </label>)}
    </fieldset>}
    {loading && <p role="status">Loading saved repair settings…</p>}
    {context && <p>Repository: {context.repository.repository}. Repairs use this Product’s saved validation checks and GitHub connection.</p>}
    {!loading && <p>Delivery: {deliveryMode === 'auto_merge' ? 'Automatically merge after checks pass.' : 'Create a PR for review.'}</p>}
    {!receipt && deliveryMode === 'auto_merge' && context && !context.auto_merge_allowed && <p role="alert">Automatic merge is not enabled in this repository’s ADP policy. Choose Create a PR or have the repository owner enable it.</p>}
    {Boolean(criteria?.length) && <details><summary>Required validation</summary><ul>{criteria?.map((item, index) => <li key={index}>{item}</li>)}</ul></details>}
    {Boolean(constraints?.length) && <details><summary>Retained review constraints</summary>
      <ul>{constraints?.map((constraint, index) => <li key={index}>{constraint}</li>)}</ul>
    </details>}
    {!loading && <p>{autoRescan
      ? 'Verification rescan selected: this repair includes one additional paid scan under the Product’s existing limits. ADP updates the Security source to the published PR commit for this scan.'
      : 'Verification rescan not selected: ADP will open a pull request after repository checks pass. Security verification will remain pending.'}
      {' '}Change the default for new repairs in this Product’s Security settings. {deliveryMode === 'auto_merge' ? 'ADP merges after the selected checks pass, subject to GitHub’s required approvals.' : 'Review and merge the pull request through the repository’s usual process.'}</p>}
    {(!receipt?.task_id || (!watching && !finished(receipt))) && <button type="button"
      disabled={busy || loading || !ready || receipt?.state === 'delivery_limit_exceeded' || (!receipt && deliveryMode === 'auto_merge' && !context?.auto_merge_allowed)} onClick={() => void handoff()}>
      {receipt ? (autoRescan ? 'Continue repair and verification' : 'Continue repair') : deliveryMode === 'auto_merge' ? 'Repair and merge' : (autoRescan ? 'Repair and verify' : 'Repair and open PR')}
    </button>}
    {receipt && <div aria-live="polite">
      <p role="status">{progress(receipt)}</p>
      {receipt.task_observation?.state === 'failed' && receipt.task_observation.error && <p role="alert">
        {receipt.task_observation.error.message} ({receipt.task_observation.error.code})
        {' '}This Task has stopped. Ask an ADP operator to resolve the failure; continuing this saved repair cannot restart it.
      </p>}
      {prUrl && <p><a href={prUrl} target="_blank" rel="noopener noreferrer">Open pull request{receipt.publication?.number ? ` #${receipt.publication.number}` : ''}</a></p>}
      {receipt.publication?.validation_status === 'passed' && <p>Repository checks passed. The pull request follows the repository’s normal review process.</p>}
      <button type="button" disabled={busy} onClick={() => void refresh()}>Refresh repair status</button>
      {receipt.fixed && <p>Verified in revision {receipt.verified_revision}. Merge and deployment status are tracked separately.</p>}
      {receipt.state === 'findings_remain' && <p>The complete verification scan still reports findings. Review its results before treating this repair as complete.</p>}
      {receipt.state === 'pr_ready_unverified' && <p>Repository checks passed. No verification rescan was requested; the vulnerabilities remain unverified.</p>}
      {receipt.merge?.reason_codes.length ? <p>Merge: {receipt.merge.reason_codes.map(reason => reason.replace(/_/g, ' ')).join(', ')}.</p> : null}
      {receipt.merge && ['blocked', 'outcome_unknown'].includes(receipt.merge.state) && <button type="button" disabled={busy}
        onClick={() => void continueMerge()}>{receipt.merge.state === 'outcome_unknown' ? 'Reconcile merge outcome' : 'Continue automatic merge'}</button>}
      {receipt.merge?.merge_commit && <p>Merged commit: {receipt.merge.merge_commit}. Deployment status is tracked separately.</p>}
      <details><summary>Repair references</summary><p>State: {receipt.state}. Task: {receipt.task_id ?? 'not submitted'}.</p>
        {receipt.candidate_run_id && <p>Verification run: {receipt.candidate_run_id}. State: {receipt.candidate_run_state ?? 'pending'}.</p>}
        {receipt.candidate_result_id && <p>Verification result: {receipt.candidate_result_id}.</p>}
      </details>
    </div>}
    {receipt?.task_id && <TaskEventStream taskId={receipt.task_id} isOpen presentation="progress" onTerminal={() => void refresh()} />}
    {error && <p role="alert">{error}</p>}
  </article>;
}

export default function SecurityContinuumResults(props: { productId: string; projectId: string; result: SecurityResult; productAutoRescan?: boolean; productDeliveryMode?: 'pull_request' | 'auto_merge' }) {
  const continuum = props.result.continuum;
  if (!continuum) return null;
  const patches = continuum.artifacts.filter(item => ['PATCH', 'REMEDIATION_PROPOSAL'].includes(item.artifactType));
  return <section aria-label="Continuum remediation"><h4>Vulnerability remediation</h4>
    <p>{patches.length ? 'Review the proposed fixes, then start a repair. ADP works through related findings together, runs repository checks, and opens one pull request for the selected fixes. New repairs show a task board below as the agent works. A verification rescan is optional in the Product’s Security settings; continue the saved repair when you return.' : 'No patch was returned for this scan. Review the validation evidence and findings.'}</p>
    {patches.map(artifact => <Patch key={`${props.productId}:${props.projectId}:${props.result.result_id}:${artifact.artifactId}`} {...props} artifact={artifact} patches={patches} />)}
  </section>;
}
