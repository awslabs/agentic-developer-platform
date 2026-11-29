import type { DevOpsFinding } from '@/services/l5Services';

export default function DevOpsFindings({ findings }: { findings: DevOpsFinding[] }) {
  return <section aria-label="DevOps findings">
    <h4>Findings</h4>
    <p>These are AWS’s conclusions. A ruled-out hypothesis is not a confirmed issue.</p>
    {!findings.length && <p>No findings are indexed for this result.</p>}
    <ul className="space-y-4">{findings.map(item => <li key={item.finding_id}>
      {item.kind === 'operational_finding' ? <>
        <strong>{item.claim}</strong>
        <p>{item.validation === 'contradicted' ? 'Ruled out by AWS'
          : item.validation === 'supported' ? 'Confirmed by AWS'
            : `Not confirmed${item.devops?.resolution ? ` · AWS status: ${item.devops.resolution}` : ''}`}</p>
        {item.devops?.description && <p>{item.devops.description}</p>}
        {item.devops?.resolution_reason && <p>{item.devops.resolution_reason}</p>}
        <details><summary>Finding evidence</summary>
          <p>Native finding: {item.native_id}</p>
          <p>Journal record: {item.devops?.record_id}</p>
          {item.devops?.resolution && <p>AWS status: {item.devops.resolution}</p>}
          {Boolean(item.devops?.supporting_observations.length) && <p>Supporting observations: {item.devops?.supporting_observations.join(', ')}</p>}
          <p>See the retained investigation report for the original evidence.</p>
        </details>
      </> : <>{item.claim}: {item.validation}</>}
    </li>)}</ul>
  </section>;
}
