import { costSummary, describeFailure, useDevBox } from '@/hooks/useDevBox';

/**
 * Chat action for the owner's EC2 Crew box. One click runs `useDevBox().openBox()` (#8140):
 * ensure/start → enroll this host automatically when needed → wait for Crew → resolve the
 * dashboard destination → open it. The tab is opened only once the destination is known; if
 * the browser blocks that late pop-up the resolved URL is offered as a visible link.
 */
export default function OpenMyCrewBox({ handoffUrl }: { handoffUrl: string }) {
  const { phase, failure, cost, pendingDestination, openBox } = useDevBox();
  const open = () => { void openBox(handoffUrl); };
  return <section aria-label="EC2 Crew">
    <button type="button" onClick={open} disabled={phase !== null}>Open my EC2 Crew</button>
    {phase && <p role="status">{phase}</p>}
    {pendingDestination && <p><a href={pendingDestination} target="_blank" rel="noopener noreferrer">Open in new tab</a></p>}
    {failure && <p role="alert">{describeFailure(failure)}{' '}
      {!pendingDestination && <button type="button" onClick={open}>Retry</button>}</p>}
    <p>{costSummary(cost)}</p>
  </section>;
}
