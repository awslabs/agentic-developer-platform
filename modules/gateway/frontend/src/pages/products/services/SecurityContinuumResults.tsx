import { useEffect, useState } from 'react';
import { prepareContinuumRemediation, startContinuumRemediationTask, verifyContinuumRemediation, uploadContinuumPatchArtifacts,
  type SecurityResult, type SecurityRemediationReceipt, type ContinuumArtifact } from '@/services/l5Services';

function Patch({ productId, projectId, result, artifact }: {
  productId: string; projectId: string; result: SecurityResult; artifact: ContinuumArtifact;
}) {
  const [alias, setAlias] = useState('');
  const [criteria, setCriteria] = useState('');
  const [candidate, setCandidate] = useState('');
  const [receipt, setReceipt] = useState<SecurityRemediationReceipt | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const patch = artifact.body?.patch ?? artifact.body?.remediationProposal;
  useEffect(() => {
    let current = true;
    void verifyContinuumRemediation(productId, projectId, result.result_id, artifact.artifactId).then(saved => {
      if (!current) return;
      setReceipt(saved);
      const inputs = saved.task_request.inputs as { repository_binding?: string } | undefined;
      setAlias(inputs?.repository_binding ?? '');
      setCriteria((saved.task_request.acceptance_criteria as string[] | undefined)?.join('\n') ?? '');
    }).catch(() => { /* No reviewed handoff exists yet. */ });
    return () => { current = false; };
  }, [productId, projectId, result.result_id, artifact.artifactId]);
  if (!patch) return null;
  async function handoff() {
    setBusy(true); setError('');
    try {
      let prepared = await prepareContinuumRemediation(productId, projectId, result.result_id, artifact.artifactId,
        alias.trim(), criteria.split('\n').map(item => item.trim()).filter(Boolean));
      setReceipt(prepared);
      if (prepared.state === 'delivery_limit_exceeded') {
        setError('The patch exceeds the delivery limit of four 256 KiB Task artifacts. The patch and review remain retained for download and reviewed delivery.');
        return;
      }
      prepared = await uploadContinuumPatchArtifacts(productId, projectId, result.result_id, artifact.artifactId, prepared);
      setReceipt(prepared);
      // The request/key are durably retained before Task submission. Repeating
      // this operation after a lost response reuses the exact Task request.
      const task = await startContinuumRemediationTask(prepared);
      setReceipt(await verifyContinuumRemediation(productId, projectId, result.result_id, artifact.artifactId, task.task_id));
    } catch { setError('Delivery was not confirmed. Retry this same patch handoff; its original request is retained. Task access and repository validation must be enrolled for your account.'); }
    finally { setBusy(false); }
  }
  async function verify() {
    setBusy(true); setError('');
    try { setReceipt(await verifyContinuumRemediation(productId, projectId, result.result_id, artifact.artifactId, receipt?.task_id, candidate.trim() || undefined)); }
    catch { setError('Fix verification is incomplete. The delivery task must publish a validated commit, and the new complete scan must cover that exact revision.'); }
    finally { setBusy(false); }
  }
  return <article><h5>Proposed patch · {artifact.artifactId}</h5>
    <p>Native delivery: {patch.delivery?.status ?? 'not confirmed'}. Review the changes before starting delivery.</p>
    <details><summary>Review patch</summary><pre style={{ overflow: 'auto', maxHeight: '24rem' }}>{patch.patch}</pre></details>
    <button type="button" onClick={() => {
      const url = URL.createObjectURL(new Blob([patch.patch], { type: 'text/plain' }));
      const link = document.createElement('a'); link.href = url; link.download = `continuum-${artifact.artifactId}.patch`; link.click(); URL.revokeObjectURL(url);
    }}>Download patch</button>
    <label>Enrolled repository alias<input value={alias} disabled={busy || Boolean(receipt)} onChange={event => setAlias(event.target.value)} /></label>
    <label>Approved acceptance criteria (one per line)<textarea value={criteria} disabled={busy || Boolean(receipt)} onChange={event => setCriteria(event.target.value)} /></label>
    <button type="button" disabled={busy || !alias.trim() || !criteria.trim() || Boolean(receipt?.task_id)} onClick={() => void handoff()}>Review accepted — start validated delivery</button>
    {receipt && <div><p>Remediation status: {receipt.state}. {receipt.task_id && `Task ${receipt.task_id}.`}</p>
      {receipt.task_observation?.validated_commit && <p>Validated revision: {receipt.task_observation.validated_commit}. Run Continuum against this saved Product revision, then select its result below.</p>}
      <label>Rescan result ID<input value={candidate} onChange={event => setCandidate(event.target.value)} /></label>
      <button type="button" disabled={busy} onClick={() => void verify()}>Refresh delivery and verify rescan</button>
      {receipt.fixed && <p>Verified in revision {receipt.verified_revision}. Merge and deployment status are tracked separately.</p>}
    </div>}
    {error && <p role="alert">{error}</p>}
  </article>;
}

export default function SecurityContinuumResults(props: { productId: string; projectId: string; result: SecurityResult }) {
  const continuum = props.result.continuum;
  if (!continuum) return null;
  const patches = continuum.artifacts.filter(item => ['PATCH', 'REMEDIATION_PROPOSAL'].includes(item.artifactType));
  return <section aria-label="Continuum remediation"><h4>Vulnerability remediation</h4>
    <p>{patches.length ? 'Review proposed fixes and send an accepted patch through validated delivery.' : 'No patch was returned for this scan. Review the validation evidence and findings.'}</p>
    {patches.map(artifact => <Patch key={artifact.artifactId} {...props} artifact={artifact} />)}
  </section>;
}
