import { useEffect, useState } from 'react';
import { TaskEventStream } from '@/components/TaskEventStream';
import { getDevOpsRemediation, type DevOpsRemediationStatus } from '@/services/l5Services';

const labels: Record<string, string> = {
  queued: 'Preparing incident remediation', admitting_task: 'Starting the ADP developer Task',
  remediation: 'ADP is fixing the confirmed findings', remediation_stopped: 'The remediation Task stopped',
  ci: 'Checking the pull request pipeline', merge: 'Completing the merge', deployment: 'Waiting for deployment',
  recovery: 'Verifying deployed recovery', recovered: 'Recovery verified', ready_for_review: 'Pull request ready for review',
  not_required: 'No confirmed findings need remediation',
};

function safeUrl(value?: string) {
  try {
    const url = new URL(value ?? '');
    if (url.protocol === 'https:' && !url.username && !url.password) return url.href;
  } catch { /* An invalid provider URL is not a link. */ }
  return undefined;
}

export default function DevOpsRemediation(props: { productId: string; projectId: string; resultId: string }) {
  return <IncidentDelivery key={`${props.productId}:${props.projectId}:${props.resultId}`} {...props} />;
}

function IncidentDelivery({ productId, projectId, resultId }: { productId: string; projectId: string; resultId: string }) {
  const [status, setStatus] = useState<DevOpsRemediationStatus | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      if (document.hidden) { timer = setTimeout(() => void refresh(), 10000); return; }
      try {
        const current = await getDevOpsRemediation(productId, projectId, resultId);
        if (disposed) return;
        setStatus(current); setError('');
        if (!['complete', 'blocked', 'skipped'].includes(current.state)) timer = setTimeout(() => void refresh(), 10000);
      } catch {
        if (!disposed) { setStatus(null); setError('Remediation status could not be refreshed. Reopen this result to retry.'); }
      }
    }
    void refresh();
    return () => { disposed = true; clearTimeout(timer); };
  }, [productId, projectId, resultId]);
  if (!error && (!status || ['not_requested', 'skipped'].includes(status.state))) return null;
  const publication = safeUrl(status?.publication?.url);
  const deployment = safeUrl(status?.recovery?.deployment?.url);
  const stages = status?.stage === 'not_required' ? [['Investigation', 'complete'], ['Remediation', 'not required']] : [
    ['Investigation', 'complete'],
    ['Remediation', status?.publication ? 'complete' : status?.task_id ? 'in progress' : 'pending'],
    ['CI', status?.ci?.state === 'passed' ? 'complete' : status?.ci?.state ?? 'pending'],
    ['Merge', status?.merge?.state === 'merged' ? 'complete' : status?.merge?.state ?? 'pending'],
    ['Deployment', status?.recovery?.deployment?.state === 'passed' ? 'complete' : status?.recovery?.deployment?.state ?? 'pending'],
    ['Recovery', status?.recovery?.state === 'verified' ? 'complete' : status?.recovery?.state ?? 'pending'],
  ];
  return <section aria-label="Incident remediation" className="space-y-3">
    <h4 className="text-base font-semibold">Remediation and recovery</h4>
    {error && <p role="alert">{error}</p>}
    {status && <>
      <p role="status">{status.state === 'blocked' ? 'Stopped — ' : ''}{labels[status.stage ?? 'queued'] ?? 'Checking incident delivery'}</p>
      <ol className="flex flex-wrap gap-4" aria-label="Incident delivery stages">{stages.map(([label, state]) =>
        <li key={label}><strong>{label}</strong>: {state === 'in progress' && status.state === 'blocked' ? 'stopped' : state}</li>)}</ol>
      {status.stage === 'ready_for_review' && <p>CI passed. The selected delivery mode leaves this request open for review.</p>}
      {status.completion_reconciliation?.state === 'verified' && <p>The Task stopped during final reporting. ADP verified its retained report and published change, then continued delivery. The original Task history is preserved.</p>}
      {publication && <p><a href={publication} target="_blank" rel="noreferrer">{status.publication?.provider === 'gitlab' ? 'Merge request' : 'Pull request'} #{status.publication?.number}</a></p>}
      {deployment && <p><a href={deployment} target="_blank" rel="noreferrer">Deployment and recovery pipeline</a></p>}
      {status.recovery?.alarm && <p>Incident alarm: {status.recovery.alarm.state}</p>}
      {status.state === 'blocked' && <p role="alert">{(status.reason_code || status.recovery?.reason_code || status.merge?.reason_codes?.join(', ') || status.ci?.reason_codes?.join(', ') || 'Delivery needs attention').replace(/_/g, ' ')}</p>}
      {status.task_id && <TaskEventStream taskId={status.task_id} isOpen presentation="timeline" />}
    </>}
  </section>;
}
