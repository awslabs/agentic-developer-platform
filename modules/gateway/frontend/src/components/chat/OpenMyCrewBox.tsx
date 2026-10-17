import { costSummary, describeFailure, useDevBox } from '@/hooks/useDevBox';

/**
 * Chat action for the owner's EC2 Crew box. The ensure/poll/open-dashboard flow lives
 * in `useDevBox` (#8094) and is shared with the Settings → Dev Box page.
 */
export default function OpenMyCrewBox({ handoffUrl }: { handoffUrl: string }) {
  const { phase, failure, cost, openDashboard } = useDevBox();
  const openBox = () => { void openDashboard(handoffUrl); };
  return <section aria-label="EC2 Crew">
    <button type="button" onClick={openBox} disabled={phase !== null}>Open my EC2 Crew</button>
    {phase && <p role="status">{phase}</p>}
    {failure && <p role="alert">{describeFailure(failure)} <button type="button" onClick={openBox}>Retry</button></p>}
    <p>{costSummary(cost)}</p>
  </section>;
}
