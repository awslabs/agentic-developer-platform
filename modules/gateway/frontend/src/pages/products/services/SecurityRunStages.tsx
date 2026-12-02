import type { SecurityRun } from '@/services/l5Services';

const stages = ['Prepare source', 'Run AWS assessment', 'Collect findings', 'Results available'];
const currentStage: Record<string, number> = {
  admitted: 0, materializing: 0, queued: 0, submitting: 1, running: 1, collecting: 2, succeeded: 3, completed: 3,
};
const failureStage: Record<string, number> = {
  materialize: 0, materializing: 0, source_capture: 0, capture: 0,
  submit: 1, submitting: 1, poll: 1, collect: 2, collecting: 2,
};

export default function SecurityRunStages({ run }: { run: SecurityRun }) {
  const failedAt = run.state === 'failed' ? failureStage[run.monitoring?.last_poll_error?.stage ?? ''] : undefined;
  const current = failedAt ?? currentStage[run.state];
  if (typeof current !== 'number') return <p role="status">Assessment status: {run.state.replace(/_/g, ' ')}. Review the latest run update below.</p>;
  return <ol className="security-run-stages" aria-label="Assessment progress">
    {stages.map((name, index) => <li key={name} aria-current={index === current ? 'step' : undefined}
      data-state={failedAt === index ? 'failed' : index < current || failedAt === undefined && current === 3 ? 'complete' : index === current ? 'active' : 'pending'}>
      <span className="security-stage-number" aria-hidden="true">{index + 1}</span>
      <div><strong>{name}</strong><span>{failedAt !== undefined
        ? index === failedAt ? 'Failed' : index < failedAt ? 'Complete' : 'Not reached'
        : index < current || current === 3 ? 'Complete' : index === current ? 'In progress' : 'Pending'}</span></div>
    </li>)}
  </ol>;
}
