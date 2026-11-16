import { useEffect, useRef, useState } from 'react';
import { readTaskBoardEvidence, type TaskBoardReference, type TaskBoardSnapshot, type TaskBoardStatus } from '@/services/taskBoard';

const columns: { status: TaskBoardStatus; label: string }[] = [
  { status: 'pending', label: 'Pending' }, { status: 'in_progress', label: 'In progress' },
  { status: 'validating', label: 'Validating' }, { status: 'done', label: 'Done' }, { status: 'blocked', label: 'Blocked' },
];

/** Read-only, durable work-item progress. A done card does not assert workflow acceptance. */
export function TaskBoard({ taskId, board, taskStatus, stale = false }: {
  taskId: string; board: TaskBoardSnapshot; taskStatus?: string; stale?: boolean;
}) {
  const [download, setDownload] = useState<string>();
  const [error, setError] = useState('');
  const request = useRef<AbortController | null>(null);
  useEffect(() => {
    setDownload(undefined); setError('');
    return () => { request.current?.abort(); request.current = null; };
  }, [taskId]);
  const done = board.items.filter(item => item.status === 'done').length;
  const terminal = ['completed', 'failed', 'cancelled'].includes(taskStatus ?? '');
  async function evidence(reference: TaskBoardReference, name: string) {
    if (request.current) return;
    const controller = new AbortController(); request.current = controller;
    setDownload(name); setError('');
    try {
      const blob = await readTaskBoardEvidence(taskId, reference, controller.signal);
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a'); link.href = url; link.download = 'task-evidence';
      link.click(); URL.revokeObjectURL(url);
    } catch {
      if (!controller.signal.aborted) setError('Evidence could not be downloaded and verified. Your access may have changed.');
    } finally {
      if (request.current === controller) request.current = null;
      if (!controller.signal.aborted) setDownload(undefined);
    }
  }
  return <section aria-label="Task board" className="space-y-3 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
    <div>
      <h4 className="font-semibold">{board.title}</h4>
      <p aria-live="polite" className="text-sm">{done} of {board.items.length} work items done</p>
      <progress className="h-2 w-full accent-blue-600" aria-label="Reported work-item completion" value={done} max={board.items.length} />
      <p className="text-sm text-gray-600 dark:text-gray-400">Agent-reported progress. Final validation and delivery are tracked separately.</p>
      {terminal && <p className="text-sm">The Task {taskStatus}. Cards retain their last reported state.</p>}
      {stale && <p role="status" className="text-sm">Work-item updates could not be confirmed. Showing the last recorded board.</p>}
    </div>
    {board.acceptance_criteria.length > 0 && <details><summary className="cursor-pointer text-sm font-medium">Task acceptance criteria</summary>
      <ul className="list-disc space-y-1 pl-5 text-sm">{board.acceptance_criteria.map((criterion, index) => <li key={index}>{criterion}</li>)}</ul>
    </details>}
    <div className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 14rem), 1fr))' }}>
      {columns.map(column => <section key={column.status} aria-label={`${column.label} work items`} className="min-w-0 rounded-md bg-gray-50 p-2 dark:bg-gray-900">
        <h5 className="mb-2 text-sm font-semibold">{column.label} ({board.items.filter(item => item.status === column.status).length})</h5>
        <ul className="space-y-2">
          {board.items.filter(item => item.status === column.status).map(item => <li key={item.id}>
            <article aria-label={item.title} className="space-y-2 break-words rounded border border-gray-200 bg-white p-3 text-sm dark:border-gray-700 dark:bg-gray-800">
              <h6 className="font-semibold">{item.title}</h6>
              {item.activity && <p>{terminal || item.status === 'done' ? 'Last activity: ' : 'Current activity: '}{item.activity}</p>}
              {item.dependencies.length > 0 && <p className="text-xs text-gray-600 dark:text-gray-400">Depends on: {item.dependencies.map(id => board.items.find(other => other.id === id)?.title ?? id).join('; ')}</p>}
              <details><summary className="cursor-pointer font-medium">Work-item details</summary>
                <p className="mt-2 whitespace-pre-wrap">{item.description}</p>
                {item.acceptance_criteria.length > 0 && <><p className="mt-2 font-medium">Acceptance criteria</p>
                  <ul className="list-disc pl-4">{item.acceptance_criteria.map((criterion, index) => <li key={index}>{criterion}</li>)}</ul>
                </>}
                {item.input_refs.length > 0 && <ul aria-label={`Inputs for ${item.title}`} className="mt-2 space-y-1">
                  {item.input_refs.map((reference, index) => <li key={`${reference.artifact_id}:${reference.pointer ?? ''}:${index}`}>
                    <button type="button" className="text-blue-600 underline dark:text-blue-400" disabled={Boolean(download)}
                      onClick={() => void evidence(reference, `${item.id}:input:${index}`)}>
                      {download === `${item.id}:input:${index}` ? 'Downloading input…' : `Download input ${index + 1}`}
                    </button>
                  </li>)}
                </ul>}
              </details>
              {item.evidence_refs.length > 0 && <ul aria-label={`Evidence for ${item.title}`} className="space-y-1">
                {item.evidence_refs.map((reference, index) => <li key={`${reference.artifact_id}:${reference.pointer ?? ''}:${index}`}>
                  <button type="button" className="text-blue-600 underline dark:text-blue-400" disabled={Boolean(download)}
                    onClick={() => void evidence(reference, `${item.id}:${index}`)}>
                    {download === `${item.id}:${index}` ? 'Downloading evidence…' : `Download evidence ${index + 1}`}
                  </button>
                </li>)}
              </ul>}
            </article>
          </li>)}
        </ul>
        {!board.items.some(item => item.status === column.status) && <p className="text-xs text-gray-500 dark:text-gray-400">No work items</p>}
      </section>)}
    </div>
    {error && <p role="alert" className="text-sm">{error}</p>}
  </section>;
}
