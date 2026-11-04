import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { DevOpsBadge } from './DevOpsPresentation';
import { useEffect, useRef, useState } from 'react';
import { DevOpsReportError, readDevOpsInvestigationReport, type DevOpsReport } from '@/services/devopsInvestigationReport';
import type { DevOpsResult, SecurityScope } from '@/services/l5Services';

interface Props { productId: string; projectId: string; scope: SecurityScope; result: DevOpsResult; onAccessDenied: () => void }
const text = (value: unknown) => typeof value === 'string' ? value : JSON.stringify(value, null, 2);
function investigationQuestion(report: DevOpsReport) {
  const description = report.task.description ?? report.task.content;
  if (report.evidence.kind === 'devops_investigation' && typeof description === 'string') {
    try {
      const request: unknown = JSON.parse(description);
      if (request && typeof request === 'object' && 'question' in request && typeof request.question === 'string') return request.question;
    } catch { /* Native descriptions can also be plain text. */ }
  }
  return description;
}
function Content({ value }: { value: unknown }) {
  if (value === null || value === undefined) return null;
  if (Array.isArray(value)) return <ul className="list-disc space-y-2 pl-5">{value.map((item, index) => <li key={index}><Content value={item} /></li>)}</ul>;
  if (typeof value === 'object') return <dl className="space-y-2">{Object.entries(value).map(([key, item]) => <div key={key}>
    <dt className="font-medium">{key.replace(/([a-z])([A-Z])/g, '$1 $2').replace(/_/g, ' ')}</dt>
    <dd className="mt-1"><Content value={item} /></dd>
  </div>)}</dl>;
  return <div className="devops-report"><ReactMarkdown remarkPlugins={[remarkGfm]} components={{ a: ({ children }) => <span>{children}</span>, img: ({ alt }) => <span>{alt}</span> }}>{String(value)}</ReactMarkdown></div>;
}

export default function DevOpsInvestigationReport({ productId, projectId, scope, result, onAccessDenied }: Props) {
  const selection = JSON.stringify([productId, projectId, scope, result.result_id, result.run_id, result.revision,
    result.origin, result.native_job_ref, result.native_task_id, result.evidence_ref]);
  const generation = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const [state, setState] = useState<{ selection: string; busy?: boolean; report?: DevOpsReport; error?: string } | null>(null);
  useEffect(() => {
    generation.current += 1;
    controller.current?.abort();
    return () => { generation.current += 1; controller.current?.abort(); };
  }, [selection]);
  const current = state?.selection === selection ? state : null;

  async function read() {
    controller.current?.abort();
    const abort = new AbortController();
    controller.current = abort;
    const request = ++generation.current;
    setState({ selection, busy: true });
    try {
      const report = await readDevOpsInvestigationReport(productId, projectId, scope, result, abort.signal);
      if (!abort.signal.aborted && request === generation.current) setState({ selection, report });
    } catch (failure) {
      if (abort.signal.aborted || request !== generation.current) return;
      const status = (failure as { status?: number })?.status;
      const denied = status === 401 || status === 403 || status === 404;
      setState({ selection, error: denied
        ? 'Report access is no longer available. Refresh DevOps results and check your access to this project.'
        : failure instanceof DevOpsReportError ? failure.message
          : 'The retained report could not be read and verified. Refresh results and retry; if this continues, ask the platform administrator to inspect the report evidence.' });
      if (denied) onAccessDenied();
    }
  }

  return <section aria-label="DevOps investigation report" className="devops-report space-y-3">
    <h4 className="text-base font-semibold">Investigation report</h4>
    <p>Read the retained native observations and operational recommendations for this result.</p>
    <button type="button" onClick={() => void read()} disabled={current?.busy}>Read investigation report</button>
    {current?.busy && <p role="status">Reading and verifying retained report…</p>}
    {current?.error && <p role="alert">{current.error}</p>}
    {current?.report && <>
      <div className="devops-panel-heading"><h4>Investigation question</h4><DevOpsBadge value={text(current.report.task.status) || 'unknown'} /></div>
      <Content value={investigationQuestion(current.report)} />
      <details><summary>Investigation observations ({current.report.journal.length})</summary>
      {!current.report.journal.length && <p>No journal observations were retained in this report.</p>}
      <ol className="list-decimal space-y-4 pl-5">{current.report.journal.map((entry, index) => <li key={index}>
        <Content value={entry.content ?? entry} />
      </li>)}</ol></details>
      <h5 className="pt-2 font-semibold">Operational recommendations</h5>
      {!current.report.recommendations.length && <p>No operational recommendations were retained in this report.</p>}
      {current.report.recommendations.map((entry, index) => <article key={index} className="devops-panel space-y-2">
        <h6 className="font-semibold">{typeof entry.title === 'string' ? entry.title : `Recommendation ${index + 1}`}</h6>
        {Boolean(entry.priority || entry.status) && <p>Priority: {text(entry.priority) || 'not reported'}; status: {text(entry.status) || 'not reported'}.</p>}
        <Content value={entry.content ?? entry} />
      </article>)}
      <details><summary>Complete retained evidence</summary>
        <pre className="whitespace-pre-wrap break-words">{JSON.stringify(current.report.evidence, null, 2)}</pre>
      </details>
    </>}
  </section>;
}
