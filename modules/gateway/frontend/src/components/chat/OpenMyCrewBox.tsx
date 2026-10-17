import { Link } from 'react-router-dom';
import { costSummary, describeFailure, useDevBox } from '@/hooks/useDevBox';

/**
 * Chat action for the owner's EC2 Crew box. The ensure/poll/open-dashboard flow lives
 * in `useDevBox` (#8094) and is shared with the Settings → Dev Box page. The tab is
 * opened only once the dashboard destination is resolved; if the browser blocks that
 * late pop-up the resolved URL is offered as a visible link instead of a blank tab.
 */
export default function OpenMyCrewBox({ handoffUrl }: { handoffUrl: string }) {
  const { phase, failure, cost, pendingDestination, enrollmentRequired, openDashboard } = useDevBox();
  const openBox = () => { void openDashboard(handoffUrl); };
  return <section aria-label="EC2 Crew">
    <button type="button" onClick={openBox} disabled={phase !== null}>Open my EC2 Crew</button>
    {phase && <p role="status">{phase}</p>}
    {pendingDestination && <p><a href={pendingDestination} target="_blank" rel="noopener noreferrer">Open in new tab</a></p>}
    {failure && <p role="alert">{describeFailure(failure)}{' '}
      {enrollmentRequired && <Link to="/settings/dev-box">Enroll this host</Link>}{' '}
      {!pendingDestination && <button type="button" onClick={openBox}>Retry</button>}</p>}
    <p>{costSummary(cost)}</p>
  </section>;
}
