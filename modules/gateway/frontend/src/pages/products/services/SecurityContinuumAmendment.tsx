import type { SecurityRemediationReceipt } from '@/services/l5Services';

export function hasPublicationAmendment(receipt: SecurityRemediationReceipt) {
  return 'publication_amendment' in receipt || 'amended_publication' in receipt;
}

export function confirmedPublicationAmendment(receipt: SecurityRemediationReceipt) {
  const amendment = receipt.publication_amendment;
  const original = receipt.publication;
  const amended = receipt.amended_publication;
  const revision = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{40}$/.test(value);
  const digest = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
  if (!amendment || amendment.schema !== 'remediation-publication-amendment/v1'
    || typeof amendment.operation_id !== 'string' || !amendment.operation_id
    || !['prepared', 'running', 'unknown', 'confirmed', 'blocked'].includes(amendment.state)
    || !revision(amendment.source_head_revision) || !original || original.validation_status !== 'passed'
    || original.head_revision !== amendment.source_head_revision
    || receipt.task_observation?.validated_commit !== amendment.source_head_revision
    || !digest(amendment.plan_sha256) || !revision(amendment.upstream_commit)
    || !Array.isArray(amendment.paths) || !amendment.paths.length
    || amendment.paths.some(path => typeof path !== 'string' || !path.trim())
    || new Set(amendment.paths).size !== amendment.paths.length
    || !digest(amendment.correction_sha256)
    || (amendment.reason_code !== null && typeof amendment.reason_code !== 'string')
    || amendment.validation_inherited !== true || amendment.validation_reexecuted !== false
    || (amendment.scan_revision !== undefined && (!receipt.fixed || receipt.verified_revision !== amendment.scan_revision
      || amendment.scan_revision !== amendment.source_head_revision))) return null;
  if (amendment.state !== 'confirmed') {
    return amendment.head_revision === undefined && !('amended_publication' in receipt) ? amendment : null;
  }
  if (!revision(amendment.head_revision) || amendment.head_revision === amendment.source_head_revision
    || !amended || amended.validation_status !== 'inherited' || !digest(amended.equivalence_receipt_sha256)
    || amended.amendment_operation_id !== amendment.operation_id || amended.head_revision !== amendment.head_revision
    || amended.source_head_revision !== amendment.source_head_revision
    || amended.provider !== original.provider || amended.url !== original.url
    || amended.number !== original.number || amended.branch !== original.branch
    || (receipt.merge && receipt.merge.head_revision !== amendment.head_revision)) return null;
  return amendment;
}

export function SecurityContinuumAmendment({ receipt }: { receipt: SecurityRemediationReceipt }) {
  if (!hasPublicationAmendment(receipt)) return null;
  const amendment = confirmedPublicationAmendment(receipt);
  if (!amendment) return <p role="alert">The saved CI correction could not be confirmed. Refresh repair status before continuing.</p>;
  return <section aria-label="CI workflow correction">
    <h6>CI workflow correction</h6>
    <p>{amendment.state === 'prepared' ? 'ADP has prepared a correction to the pull request’s CI workflow.'
      : amendment.state === 'running' ? 'ADP is applying the saved CI correction.'
        : amendment.state === 'unknown' ? 'The CI correction outcome is unconfirmed. The original repair and its evidence are retained.'
          : amendment.state === 'blocked' ? 'The CI correction has stopped.'
            : 'The CI correction is published. GitHub checks apply to the corrected PR head.'}</p>
    {amendment.reason_code && <p>CI correction: {amendment.reason_code.replace(/_/g, ' ')}.</p>}
    <dl>
      <dt>Original repair validation revision</dt><dd><code>{amendment.source_head_revision}</code></dd>
      {amendment.state === 'confirmed' && <><dt>Corrected PR head</dt><dd><code>{amendment.head_revision}</code></dd></>}
      {amendment.scan_revision && <><dt>Verification scan revision</dt><dd><code>{amendment.scan_revision}</code></dd></>}
    </dl>
    <p>The original repair validation remains attached to its original revision; the CI correction does not rerun it.</p>
  </section>;
}
