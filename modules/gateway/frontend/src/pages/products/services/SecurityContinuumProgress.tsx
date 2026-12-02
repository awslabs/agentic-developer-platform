import type { SecurityContinuumWork } from '@/services/l5Services';

export default function SecurityContinuumProgress({ work, active }: { work?: SecurityContinuumWork; active: boolean }) {
  const findings = work?.finding_counts;
  const issues = work?.issue_counts;
  const verified = work?.inventory_complete && work.state !== 'unknown' && findings && issues
    && [findings.CONFIRMED, findings.DISCARDED, findings.SUBMITTED, findings.VALIDATING,
      issues.CREATED, issues.IN_PROGRESS, issues.COMPLETED, issues.FAILED]
      .every(value => Number.isSafeInteger(value) && value >= 0);

  return <div className="security-note" role="status" aria-label="Continuum progress">
    {work?.state === 'unknown' ? <p>Continuum progress could not be verified at the last check.</p>
      : verified ? <>
        {active && work.state === 'pending' && work.scan_status === 'SUCCEEDED'
          && <p>The AWS scan has finished. Continuum is still processing findings and generating remediation patches.</p>}
        <p>Findings: {findings.CONFIRMED} confirmed · {findings.SUBMITTED + findings.VALIDATING} being checked.</p>
        <p>Fix jobs: {issues.COMPLETED} completed · {issues.CREATED + issues.IN_PROGRESS} in progress · {issues.FAILED} failed.</p>
      </> : <p>Finding and fix progress has not been reported yet.</p>}
  </div>;
}
