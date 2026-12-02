import { useEffect, useRef, useState } from 'react';
import type { TaskArtifactRef, TaskEvidence as Evidence } from '@/services/taskActivity';
import { readTaskBoardEvidence } from '@/services/taskBoard';

export function TaskEvidence({ taskId, evidence }: { taskId: string; evidence: Evidence | null }) {
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState('');
  const request = useRef<AbortController | null>(null);
  useEffect(() => {
    setBusy(null);
    setError('');
    return () => { request.current?.abort(); request.current = null; };
  }, [taskId, evidence]);

  async function download(reference: TaskArtifactRef) {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(reference.artifact_id);
    setError('');
    try {
      const blob = await readTaskBoardEvidence(taskId, reference, controller.signal);
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      try {
        const link = document.createElement('a');
        link.href = url;
        link.download = 'task-evidence';
        link.click();
      } finally { URL.revokeObjectURL(url); }
    } catch {
      if (!controller.signal.aborted) setError('Evidence is unavailable. It may have expired or your source access may have changed.');
    } finally {
      if (request.current === controller) request.current = null;
      if (!controller.signal.aborted) setBusy(null);
    }
  }

  if (!evidence?.supplied.length) return null;
  return <section aria-label="Task evidence" className="space-y-2 rounded border p-3 text-sm">
    <h4 className="font-medium">Task evidence</h4>
    <p>{evidence.supplied.length} attachment(s) supplied. {evidence.cited === null
      ? 'Use has not been reported yet.'
      : `${evidence.cited.length} cited in the final report.`}</p>
    <ul className="space-y-2">{evidence.supplied.map((ref, index) => <li key={ref.artifact_id}>
      <button type="button" className="text-blue-600 underline dark:text-blue-400" disabled={busy !== null} onClick={() => void download(ref)}>
        {busy === ref.artifact_id ? 'Verifying attachment…' : `Download attachment ${index + 1}`}
      </button>
      {evidence.cited !== null && <span> · {evidence.cited.some(cited => cited.artifact_id === ref.artifact_id) ? 'Cited in final report' : 'Not cited in final report'}</span>}
      <details><summary className="cursor-pointer">Source details</summary>
        <p className="break-all">{ref.artifact_id} · version {ref.version}<span className="block">SHA-256: {ref.content_sha256}</span></p>
      </details>
    </li>)}</ul>
    {error && <p role="alert">{error}</p>}
  </section>;
}
