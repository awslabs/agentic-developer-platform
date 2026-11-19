import { useEffect, useRef, useState } from 'react';
import { readTaskBoardEvidence } from '@/services/taskBoard';
import type { TaskValidationResult, TaskValidationSnapshot } from '@/services/taskValidation';

export function TaskValidationResults({ taskId, snapshot, stale }: {
  taskId: string; snapshot: TaskValidationSnapshot; stale: boolean;
}) {
  const request = useRef<AbortController | null>(null);
  const [downloading, setDownloading] = useState<string>();
  const [error, setError] = useState('');
  useEffect(() => {
    setDownloading(undefined); setError('');
    return () => { request.current?.abort(); request.current = null; };
  }, [taskId]);
  async function evidence(item: TaskValidationResult) {
    if (request.current) return;
    const controller = new AbortController(); request.current = controller;
    setDownloading(item.call_id); setError('');
    try {
      const blob = await readTaskBoardEvidence(taskId, item.evidence, controller.signal);
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a'); link.href = url; link.download = `${item.check}-validation.json`;
      link.click(); URL.revokeObjectURL(url);
    } catch {
      if (!controller.signal.aborted) setError('Validation evidence could not be downloaded and verified.');
    } finally {
      if (request.current === controller) request.current = null;
      if (!controller.signal.aborted) setDownloading(undefined);
    }
  }
  return <section aria-label="Repository check results" className="space-y-2 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
    <h4 className="font-semibold">Repository check results</h4>
    <p className="text-sm">Verified check results for each recorded commit.</p>
    {(stale || snapshot.status === 'unavailable') && <p role="status">Current validation results are unavailable.
      {snapshot.items.length > 0 && ' Showing previously verified results for this attempt.'}</p>}
    {!stale && snapshot.status === 'available' && snapshot.items.length === 0 && <p>No verified check results yet.</p>}
    {snapshot.omitted_count > 0 && <p>{snapshot.omitted_count} older check results are omitted from this view.</p>}
    {[...snapshot.items].reverse().map(item => <article key={item.call_id} aria-label={`${item.check}: ${item.status}`} className="space-y-1 border-t py-2 text-sm">
      <p className="font-semibold">{item.check}: {item.status === 'passed' ? 'Passed' : 'Failed'}</p>
      <p className="break-all">Commit: <code>{item.commit}</code></p>
      <p>Reason: {item.reason.replace(/_/g, ' ')} · Exit code: {item.exit_code ?? 'Not reported'}</p>
      <p>{item.completed_at}</p>
      <button type="button" className="text-blue-600 underline dark:text-blue-400" disabled={Boolean(downloading)} onClick={() => void evidence(item)}>
        {downloading === item.call_id ? 'Downloading validation evidence…' : 'Download validation evidence'}
      </button>
    </article>)}
    {error && <p role="alert">{error}</p>}
  </section>;
}
