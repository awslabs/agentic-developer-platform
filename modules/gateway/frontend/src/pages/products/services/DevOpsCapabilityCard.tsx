import { useId, type ReactNode } from 'react';

type Capability = 'investigation' | 'automatic_incident' | 'release_readiness' | 'release_verification';
// Excerpts checked against the linked AWS guides on 2026-11-26.
const descriptions: Record<Capability, { title: string; quote: string; url: string; scope: string }> = {
  investigation: {
    title: 'Investigation',
    quote: 'It will create an investigation plan, collect findings, determine a root cause, and offer to generate a mitigation plan.',
    url: 'https://docs.aws.amazon.com/devopsagent/latest/userguide/production-operations-autonomous-incident-response.html',
    scope: 'In ADP: describe an incident for the saved workload, then follow its progress and findings in Runs and Results.',
  },
  automatic_incident: {
    title: 'Automatic incident response',
    quote: 'You can use webhooks to send events to AWS DevOps Agent.',
    url: 'https://docs.aws.amazon.com/devopsagent/latest/userguide/production-operations-autonomous-incident-response.html',
    scope: 'In ADP: start an investigation when a selected CloudWatch workload alarm enters ALARM. Uses the workload and AWS account above.',
  },
  release_readiness: {
    title: 'Release readiness',
    quote: 'Code Change Risk Analysis evaluates your code changes for cross-repository dependency risks, internal standards compliance, access-control correctness, and risks to your production environments.',
    url: 'https://docs.aws.amazon.com/devopsagent/latest/userguide/release-management-release-readiness-code-review.html',
    scope: 'In ADP: prepare repository, commit and pipeline settings. Release readiness execution is not available yet.',
  },
  release_verification: {
    title: 'Release verification',
    quote: 'Release testing generates and executes test plans to validate code changes in realistic environments.',
    url: 'https://docs.aws.amazon.com/devopsagent/latest/userguide/working-with-devops-agent-release-testing.html',
    scope: 'In ADP: prepare deployment and test settings. Release verification execution is not available yet. AWS will remove this release testing capability on December 2, 2026.',
  },
};

export default function DevOpsCapabilityCard({ capability, status, attention = false, children }: {
  capability: Capability; status: string; attention?: boolean; children: ReactNode;
}) {
  const id = useId();
  const description = descriptions[capability];
  return <section className="blueprint-card devops-capability-card" aria-labelledby={id}>
    <header className="devops-capability-header">
      <h3 id={id}>{description.title}</h3>
      <span className="devops-capability-status" data-attention={attention || undefined}>{status}</span>
    </header>
    <div className="devops-capability-description">
      <p>“{description.quote}”</p>
      <a href={description.url} target="_blank" rel="noreferrer">AWS documentation ↗</a>
    </div>
    <p className="devops-capability-scope">{description.scope}</p>
    {children}
  </section>;
}
