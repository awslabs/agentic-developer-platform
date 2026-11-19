import { useEffect, useRef, useState } from 'react';
import { readTaskEvents, type TaskEvent, type TaskEvidence as Evidence } from '@/services/taskActivity';
import { applyTaskBoardUpdate, type TaskBoardSnapshot } from '@/services/taskBoard';
import { TaskEvidence } from './TaskEvidence';
import { TaskBoard } from './TaskBoard';
import { readTaskValidation, sameValidationAttempt, type TaskValidationSnapshot } from '@/services/taskValidation';
import { TaskValidationResults } from './TaskValidationResults';

function terminalStatus(value?: string) {
  return value && ['completed', 'failed', 'cancelled'].includes(value) ? value : undefined;
}

/** Durable Task events are bounded evidence, not a native client transcript. */
export function TaskEventStream({ taskId, isOpen, onTerminal, presentation = 'evidence' }: {
  taskId: string; isOpen: boolean; onTerminal?: () => void; presentation?: 'evidence' | 'progress' | 'timeline';
}) {
  const [evidence, setEvidence] = useState<Evidence | null>(null);
  const [events, setEvents] = useState<TaskEvent[]>([]);
  const [status, setStatus] = useState('Connecting…');
  const [gap, setGap] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [board, setBoard] = useState<TaskBoardSnapshot | null>(null);
  const [boardStale, setBoardStale] = useState(false);
  const [taskStatus, setTaskStatus] = useState<string>();
  const [validation, setValidation] = useState<TaskValidationSnapshot | null>(null);
  const [validationStale, setValidationStale] = useState(false);
  const currentValidation = useRef<TaskValidationSnapshot | null>(null);
  const currentBoard = useRef<TaskBoardSnapshot | null>(null);
  const cursor = useRef<string | undefined>(undefined);
  const sequence = useRef(0);
  const history = useRef<TaskEvent[]>([]);
  const timeline = useRef<HTMLOListElement | null>(null);
  const followLatest = useRef(true);
  const [readingHistory, setReadingHistory] = useState(false);
  const callback = useRef(onTerminal); callback.current = onTerminal;
  useEffect(() => {
    cursor.current = undefined; sequence.current = 0; history.current = []; currentBoard.current = null;
    setEvidence(null);
    setEvents([]); setGap(false); setBoard(null); setBoardStale(false); setTaskStatus(undefined);
    currentValidation.current = null; setValidation(null); setValidationStale(false);
    followLatest.current = true; setReadingHistory(false);
  }, [taskId]);
  useEffect(() => {
    if (timeline.current && followLatest.current) timeline.current.scrollTop = timeline.current.scrollHeight;
  }, [events, isOpen]);
  useEffect(() => {
    if (!isOpen) return;
    const controller = new AbortController();
    let terminal: string | undefined;
    let reconnect: number | undefined;
    let validationTimer: number | undefined;
    let refreshing = false, refreshAgain = false;
    function applyValidation(next: TaskValidationSnapshot | null) {
      if (controller.signal.aborted) return;
      const previous = currentValidation.current;
      if (!next) { setValidationStale(true); return; }
      if (previous && (next.observed_sequence < previous.observed_sequence || next.task_version < previous.task_version
        || next.generation < previous.generation)) return;
      if (next.status === 'unavailable' && previous && sameValidationAttempt(previous, next)) {
        const retained = { ...previous, observed_sequence: next.observed_sequence, task_version: next.task_version };
        currentValidation.current = retained; setValidation(retained); setValidationStale(true); return;
      }
      currentValidation.current = next; setValidation(next); setValidationStale(next.status !== 'available');
    }
    async function refreshValidation() {
      if (controller.signal.aborted) return;
      if (refreshing) { refreshAgain = true; return; }
      refreshing = true;
      try { applyValidation(await readTaskValidation(taskId, controller.signal)); }
      catch { if (!controller.signal.aborted) setValidationStale(true); }
      finally {
        refreshing = false;
        if (refreshAgain && !controller.signal.aborted) { refreshAgain = false; scheduleValidation(); }
      }
    }
    function scheduleValidation() {
      window.clearTimeout(validationTimer);
      validationTimer = window.setTimeout(() => void refreshValidation(), 250);
    }
    setEvidence(null);
    setStatus('Connecting…');
    void readTaskEvents(taskId, cursor.current, controller.signal, update => {
      if (controller.signal.aborted) return;
      if (update.kind === 'snapshot') {
        terminal = terminalStatus(update.status);
        setTaskStatus(update.status);
        setEvidence(update.evidence ?? null);
        currentBoard.current = update.taskBoard ?? null;
        setBoard(currentBoard.current); setBoardStale(false);
        applyValidation(update.validationResults ?? null);
        setStatus(terminal ? `Task ${terminal}` : `Connected; Task ${update.status ?? 'status unknown'}`);
        if (terminal) callback.current?.();
        return;
      }
      const event = update.event!;
      if (event.sequence <= sequence.current) return;
      const missingEvents = event.sequence !== sequence.current + 1 || event.type === 'history.gap';
      if (missingEvents) setGap(true);
      sequence.current = event.sequence; cursor.current = update.cursor;
      if ((event.type === 'progress.updated' && event.data.stage === 'validation') || event.type.startsWith('task.')) scheduleValidation();
      if (event.type === 'board.item.updated') {
        try {
          currentBoard.current = applyTaskBoardUpdate(currentBoard.current, event.data);
          setBoard(currentBoard.current);
        } catch {
          // The next authenticated snapshot repairs missing item updates. Do
          // not guess the states of cards omitted from retained event history.
          setBoardStale(true); controller.abort();
          setAttempt(value => value + 1);
          return;
        }
      }
      const next = [...history.current, event];
      let size = next.reduce((total, item) => total + JSON.stringify(item).length, 0);
      while (next.length > 128 || size > 262144) { size -= JSON.stringify(next.shift()).length; setGap(true); }
      history.current = next; setEvents(next);
      if (missingEvents && currentBoard.current) {
        setBoardStale(true); controller.abort(); setAttempt(value => value + 1);
        return;
      }
      const wasTerminal = terminal;
      terminal = terminal ?? (event.type.startsWith('task.') ? terminalStatus(event.type.slice(5)) : undefined);
      if (terminal) setTaskStatus(terminal);
      setStatus(terminal ? `Task ${terminal}` : 'Connected');
      if (terminal && !wasTerminal) callback.current?.();
    }).then(() => {
      if (!controller.signal.aborted && !terminal) {
        setStatus('Reconnecting to Task updates…'); setBoardStale(true);
        // The canonical stream deliberately closes its connection window.
        // Reconnect with the last actual event cursor to keep the board live.
        reconnect = window.setTimeout(() => setAttempt(value => value + 1), 1500);
      }
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) {
        if (cursor.current && typeof error === 'object' && error !== null && 'status' in error && error.status === 410) {
          // Expired retained history requires a fresh authorized snapshot; an
          // expired cursor is never silently promoted to a newer event ID.
          cursor.current = undefined; sequence.current = 0; history.current = [];
          setEvents([]); setGap(true); setBoardStale(true); setAttempt(value => value + 1);
          return;
        }
        setStatus('Task stream unavailable. Access may have changed or retained history may have expired.');
        setBoardStale(true);
        setEvidence(null);
      }
    });
    return () => { controller.abort(); window.clearTimeout(reconnect); window.clearTimeout(validationTimer); };
  }, [taskId, isOpen, attempt]);
  if (!isOpen) return null;
  if (presentation === 'timeline') return <section aria-label="Remediation activity" className="security-remediation-activity">
    <div className="security-panel-heading"><h4>Remediation activity</h4><span role="status">{status}</span></div>
    <p className="product-muted">Updates from the ADP developer Task. Merge status is shown above.</p>
    {gap && <p role="status">Some older updates are no longer available.</p>}
    <ol ref={timeline} className="security-activity-timeline" aria-label="Remediation timeline" aria-live="polite" aria-relevant="additions" tabIndex={0}
      onScroll={event => {
        const list = event.currentTarget;
        followLatest.current = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
        setReadingHistory(!followLatest.current);
      }}>
      {events.filter(event => event.type !== 'board.item.updated' && (typeof event.data.message === 'string' || event.type.startsWith('task.') || event.type === 'progress.updated')).map(event => <li key={event.sequence}>
        <time dateTime={event.timestamp}>{new Date(event.timestamp).toLocaleString(undefined, {
          month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit',
        })}</time>
        <strong>{typeof event.data.stage === 'string' ? event.data.stage.replace(/[_.-]/g, ' ') : event.type.replace(/[_.-]/g, ' ')}</strong>
        {typeof event.data.message === 'string' && <p className="whitespace-pre-wrap break-words">{event.data.message}</p>}
      </li>)}
    </ol>
    {readingHistory && <button type="button" onClick={() => {
      followLatest.current = true; setReadingHistory(false);
      if (timeline.current) timeline.current.scrollTop = timeline.current.scrollHeight;
    }}>Latest updates ↓</button>}
    {!events.length && <p className="product-muted">{taskStatus && terminalStatus(taskStatus)
      ? 'No retained activity messages are available. The recorded Task status is shown above.'
      : 'Waiting for Task updates…'}</p>}
    <TaskEvidence taskId={taskId} evidence={evidence} />
    <details><summary>Task details and validation checks</summary>
      {board && <TaskBoard taskId={taskId} board={board} taskStatus={taskStatus} stale={boardStale} />}
      {validation && <TaskValidationResults taskId={taskId} snapshot={validation} stale={validationStale} />}
      <button type="button" onClick={() => setAttempt(value => value + 1)}>Reconnect stream</button>
      <details><summary>Technical event details</summary><pre className="whitespace-pre-wrap break-words text-sm">{JSON.stringify(events, null, 2)}</pre></details>
    </details>
  </section>;
  return <section aria-label={presentation === 'progress' ? 'Repair Task progress' : 'Task event stream'} className="mt-4 space-y-2">
    <h3 className="font-semibold">{presentation === 'progress' ? 'Repair Task progress' : 'Task event stream'}</h3>
    <p className="text-sm">{presentation === 'progress'
      ? 'Live updates from the ADP developer Task. Repository checks and security verification are confirmed separately above.'
      : 'Retained Task events; this is not a full native agent transcript.'}</p>
    <p role="status">{status}</p>
    <TaskEvidence taskId={taskId} evidence={evidence} />
    {board && <TaskBoard taskId={taskId} board={board} taskStatus={taskStatus} stale={boardStale} />}
    {validation && <TaskValidationResults taskId={taskId} snapshot={validation} stale={validationStale} />}
    {gap && <p role="status">Some event history is omitted from this view.</p>}
    <button type="button" className="text-blue-600 underline" onClick={() => setAttempt(value => value + 1)}>Reconnect stream</button>
    <div className="max-h-96 overflow-auto" tabIndex={0} aria-label="Task events">
      {events.filter(event => event.type !== 'board.item.updated').map(event => <article key={event.sequence} className="py-2">
        {presentation === 'progress' ? <>
          <p>{typeof event.data.stage === 'string' ? event.data.stage.replace(/[_.-]/g, ' ') : event.type.replace(/[_.-]/g, ' ')} · {event.timestamp}</p>
          {typeof event.data.message === 'string' && <p className="whitespace-pre-wrap break-words">{event.data.message}</p>}
          <details><summary>Event details</summary><pre className="whitespace-pre-wrap break-words text-sm">{JSON.stringify(event.data, null, 2)}</pre></details>
        </> : <>
          <p>{event.type} · {event.timestamp}</p>
          <pre className="whitespace-pre-wrap break-words text-sm">{JSON.stringify(event.data, null, 2)}</pre>
        </>}
      </article>)}
    </div>
  </section>;
}
