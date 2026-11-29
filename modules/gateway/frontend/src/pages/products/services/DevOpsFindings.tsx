import type { DevOpsFinding } from '@/services/l5Services';

export default function DevOpsFindings({ findings }: { findings: DevOpsFinding[] }) {
  return <section aria-label="DevOps findings">
    <h4>Findings</h4>
    <p>These are AWS’s conclusions. A ruled-out hypothesis is not a confirmed issue.</p>
    {!findings.length && <p>No findings are indexed for this result.</p>}
    <ul className="space-y-4">{findings.map(item => {
      const investigation = item.devops && 'record_id' in item.devops ? item.devops : undefined;
      const review = item.devops && 'review_id' in item.devops ? item.devops : undefined;
      return <li key={item.finding_id}>
      {item.kind === 'operational_finding' ? <>
        <strong>{item.claim}</strong>
        <p>{item.validation === 'contradicted' ? 'Ruled out by AWS'
          : item.validation === 'supported' ? 'Confirmed by AWS'
            : `Not confirmed${investigation?.resolution ? ` · AWS status: ${investigation.resolution}` : ''}`}</p>
        {investigation?.description && <p>{investigation.description}</p>}
        {investigation?.resolution_reason && <p>{investigation.resolution_reason}</p>}
        <details><summary>Finding evidence</summary>
          <p>Native finding: {item.native_id}</p>
          {investigation && <p>Journal record: {investigation.record_id}</p>}
          {review && <p>Operational review: {review.review_id}</p>}
          {investigation?.resolution && <p>AWS status: {investigation.resolution}</p>}
          {Boolean(investigation?.supporting_observations?.length) && <p>Supporting observations: {investigation?.supporting_observations.join(', ')}</p>}
          <p>See the retained {review ? 'operational review' : 'investigation'} report for the original evidence.</p>
        </details>
      </> : <>{item.claim}: {item.validation}</>}
    </li>; })}</ul>
  </section>;
}
