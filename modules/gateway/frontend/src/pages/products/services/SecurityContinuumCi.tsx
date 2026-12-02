import type { SecurityRemediationReceipt } from '@/services/l5Services';
import { confirmedPublicationAmendment, hasPublicationAmendment } from './SecurityContinuumAmendment';

const revision = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{40}$/.test(value);
const identifier = (value: unknown) => typeof value === 'string' && Boolean(value.trim());
const reasons = (value: unknown) => Array.isArray(value) && value.every(identifier);

function currentHead(receipt: SecurityRemediationReceipt) {
  if (hasPublicationAmendment(receipt)) {
    const amendment = confirmedPublicationAmendment(receipt);
    return amendment?.state === 'confirmed' ? amendment.head_revision : undefined;
  }
  return receipt.publication?.head_revision;
}

export function confirmedRemediationCi(receipt: SecurityRemediationReceipt) {
  const ci = receipt.ci;
  if (!ci || !['pending', 'passed', 'blocked'].includes(ci.state)
    || !revision(ci.head_revision) || ci.head_revision !== currentHead(receipt)
    || !reasons(ci.reason_codes)) return null;
  return ci;
}

export function ciNeedsAttention(receipt: SecurityRemediationReceipt) {
  const ci = confirmedRemediationCi(receipt);
  return 'ci' in receipt && (!ci || ci.state === 'blocked');
}

export function SecurityContinuumCi({ receipt }: { receipt: SecurityRemediationReceipt }) {
  if (!('ci' in receipt)) return null;
  const ci = confirmedRemediationCi(receipt);
  return <section aria-label="CI checks">
    <h6>CI checks</h6>
    {!ci && <p role="alert">CI status could not be confirmed for the current PR revision. Refresh repair status before continuing.</p>}
    {ci && <>
      <p>{ci.state === 'pending' ? 'Required CI checks are pending for the current PR revision.'
        : ci.state === 'passed' ? 'Required CI checks passed for the current PR revision.'
          : 'CI checks failed or are blocked. The pull request remains open; automatic merge is stopped.'}</p>
      {ci.reason_codes.length > 0 && <p>CI: {ci.reason_codes.map(reason => reason.replace(/_/g, ' ')).join(', ')}.</p>}
    </>}
  </section>;
}
