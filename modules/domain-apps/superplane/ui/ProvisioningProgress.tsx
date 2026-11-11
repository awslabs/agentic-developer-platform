import { useEffect, useState } from 'react';

import { getWorkspace, isSuperseded, ScopeGuard } from './client';
import type { ProvisioningProgress, ProvisioningState } from './contract';

const statusLabels = {
  pending: 'Not started', running: 'In progress', waiting: 'Waiting',
  completed: 'Complete', failed: 'Stopped', paused: 'Needs attention', unknown: 'Status unavailable',
};

function duration(seconds: number) {
  const value = Math.max(0, Math.floor(seconds));
  return value < 60 ? `${value}s` : `${Math.floor(value / 60)}m ${value % 60}s`;
}

function Status({ state }: { state: ProvisioningState }) {
  return <span className={`shrink-0 text-xs font-medium ${state === 'completed' ? 'text-green-700 dark:text-green-400' :
    ['failed', 'paused'].includes(state) ? 'text-amber-700 dark:text-amber-400' : 'text-gray-600 dark:text-gray-300'}`}>
    {statusLabels[state]}
  </span>;
}

export function ProvisioningSteps({ progress, problem }: {
  progress: ProvisioningProgress | null;
  problem?: string | null;
}) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const expired = Boolean(progress?.execution_expires_at && Date.parse(progress.execution_expires_at) <= now);
  const stale = Boolean(progress && now - Date.parse(progress.observed_at) > 30_000);
  const displayState = (state: ProvisioningState): ProvisioningState => state === 'running'
    ? expired ? 'paused' : stale || problem ? 'unknown' : state
    : state;
  const previous = progress?.bootstrap_attempt === 'previous';
  const substages = progress?.steps.flatMap((step) => step.substeps ?? []) ?? [];
  const currentSubstage = substages.find((step) => step.id === progress?.current_substep);
  const lastCompleted = [...substages].reverse().find((step) => step.state === 'completed');
  const progressAge = progress?.last_progress_at ? now - Date.parse(progress.last_progress_at) : null;
  const awaitingProgress = progress?.bootstrap_attempt === 'current' && currentSubstage?.state === 'running'
    && progressAge !== null && progressAge >= 90_000 && !expired && !stale && !problem;
  return <section aria-label="Deployment progress" className="my-5 rounded-lg border border-gray-200 p-4 dark:border-gray-700">
    <h3 className="font-semibold">Deployment progress</h3>
    {progress ? <>
      <p className="mt-1 text-sm" role="status">{progress.completed} of {progress.total} steps complete · {progress.total - progress.completed} remaining</p>
      <progress className="my-3 h-2 w-full accent-blue-600" value={progress.completed} max={progress.total}
        aria-label="Completed deployment steps" />
      {previous && <p className="mb-3 text-sm text-amber-700 dark:text-amber-400">
        Substages show the previous attempt. A new attempt has not reported progress yet.
      </p>}
      {progress.bootstrap_attempt === 'unrecorded' && progress.steps.some((step) => step.substeps?.some((child) => child.state === 'unknown')) &&
        <p className="mb-3 text-sm text-gray-600 dark:text-gray-300">Detailed substage progress has not been reported yet.</p>}
      {awaitingProgress && <div role="status" className="mb-3 rounded bg-amber-50 p-3 text-sm text-amber-800 dark:bg-amber-950 dark:text-amber-200">
        <p>No new substage progress for {duration((progressAge ?? 0) / 1000)}. Last reported stage: {currentSubstage?.label}.</p>
        {lastCompleted && <p className="mt-1">Last completed substage: {lastCompleted.label}.</p>}
        <p className="mt-1">The worker has not reported completion or failure for this stage.</p>
      </div>}
      <ol className="space-y-4">
        {progress.steps.map((step, index) => <li key={step.id} aria-current={step.id === progress.current_step ? 'step' : undefined}
          className="min-w-0 text-sm">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-medium"><span aria-hidden="true" className="mr-2">{step.state === 'completed' ? '✓' : `${index + 1}.`}</span>{step.label}</span>
            <Status state={displayState(step.state)} />
          </div>
          {Boolean(step.substeps?.length) && <>
            <p className="ml-5 mt-1 text-xs text-gray-500 dark:text-gray-400">
              {step.substeps!.filter((child) => child.state === 'completed').length} of {step.substeps!.length} substages complete
            </p>
            <ol aria-label={`${step.label} substages`} className="ml-2 mt-2 space-y-2 border-l border-gray-200 pl-3 dark:border-gray-700">
              {step.substeps!.map((child) => <li key={child.id}
                aria-current={!previous && child.id === progress.current_substep ? 'step' : undefined}
                className={`rounded px-2 py-2 ${!previous && child.id === progress.current_substep ? 'bg-blue-50 dark:bg-blue-950' : ''}`}>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span>{child.state === 'completed' && <span aria-hidden="true">✓ </span>}{child.label}</span>
                  <Status state={displayState(child.state)} />
                </div>
                {child.detail && <p className="mt-1 text-xs text-amber-700 dark:text-amber-400">{child.detail}</p>}
                {(child.started_at || child.completed_at) && <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs text-gray-600 dark:text-gray-300">
                  {child.started_at && <span>Started <time dateTime={child.started_at} title={child.started_at}>
                    {new Date(child.started_at).toLocaleString(undefined, { timeZoneName: 'short' })}
                  </time></span>}
                  {child.completed_at && <span>Ended <time dateTime={child.completed_at} title={child.completed_at}>
                    {new Date(child.completed_at).toLocaleString(undefined, { timeZoneName: 'short' })}
                  </time></span>}
                </div>}
                {(child.elapsed_seconds != null || child.total_items != null) && <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs text-gray-600 dark:text-gray-300">
                  {child.elapsed_seconds != null && <span>Elapsed {duration(child.elapsed_seconds)}</span>}
                  {child.total_items != null && child.completed_items != null && <span>{child.completed_items} of {child.total_items} permissions prepared</span>}
                </div>}
              </li>)}
            </ol>
          </>}
        </li>)}
      </ol>
      <p className="mt-4 text-sm" role="status">{expired && progress.steps.some((step) => step.state === 'running')
        ? 'Execution authority expired. Review recovery options before continuing.'
        : stale && progress.steps.some((step) => step.state === 'running')
          ? 'Live progress updates are unavailable. Showing the last recorded result.' : progress.message}</p>
      {progress.last_progress_at && <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">
        Last recorded progress <time dateTime={progress.last_progress_at} title={progress.last_progress_at}>
          {duration((now - Date.parse(progress.last_progress_at)) / 1000)} ago
        </time>
      </p>}
    </> : <p className="mt-2 text-sm">{problem ?? 'Loading deployment steps…'}</p>}
    {progress && problem && <p role="status" className="mt-3 text-sm text-amber-700 dark:text-amber-400">
      {problem} Showing the last recorded progress.
    </p>}
  </section>;
}

export function WorkspaceDeploymentProgress({ workspaceId }: { workspaceId: string }) {
  const [progress, setProgress] = useState<ProvisioningProgress | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  useEffect(() => {
    const guard = new ScopeGuard();
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    setProgress(null);
    setProblem(null);
    const refresh = async () => {
      const result = await getWorkspace(guard, workspaceId);
      if (stopped || isSuperseded(result)) return;
      if (result.ok && result.value.id === workspaceId && result.value.provisioning_progress) {
        setProgress(result.value.provisioning_progress);
        setProblem(null);
      } else {
        if (!result.ok && 'unavailable' in result && result.unavailable.reason === 'not-permitted') setProgress(null);
        setProblem('Deployment steps are temporarily unavailable.');
      }
      timer = setTimeout(() => void refresh(), 5000);
    };
    void refresh();
    return () => { stopped = true; clearTimeout(timer); guard.supersede(); };
  }, [workspaceId]);
  return <ProvisioningSteps progress={progress} problem={problem} />;
}
