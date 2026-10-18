/**
 * Settings → Dev Box — Issues #8094, #8109, #8140.
 *
 * Owner view of the one canonical EC2 Crew box. ONE primary action, "Open my Dev Box"
 * (`useDevBox().openBox()`): it provisions or starts the box, enrolls this host automatically
 * when the Crew target is missing, waits for Crew, resolves the dashboard destination and only
 * then opens it. The label adapts to what that click will do:
 *   no box   → "Provision and open my Dev Box"
 *   stopped  → "Start and open my Dev Box"
 *   otherwise → "Open my Dev Box"
 *
 * Secondary controls derive from boxState(status, observed_state, desired_state):
 *   running        Connect via SSH / Stop / Replace (disabled: the API requires a stopped,
 *                  verified workspace) / Release
 *   stopped        Replace / Release
 *   transitioning  (requested launch, replace in flight, start/stop not yet observed) Refresh only
 *   failed         Release only
 * There is no separate Start, Enroll or Open dashboard button: the primary action covers them.
 * Failures render the named reason (operation error_class/progress, enrollment refusal, server
 * detail) with a Retry; never raw JSON.
 */
import { useState } from 'react';
import { Alert } from '@/components/ui/Alert';
import { Button } from '@/components/ui/Button';
import { Spinner } from '@/components/ui/Spinner';
import ConnectSsh from '@/components/devbox/ConnectSsh';
import Lifecycle from '@/components/devbox/Lifecycle';
import ReleaseDialog from '@/components/devbox/ReleaseDialog';
import { useAuth } from '@/hooks/useAuth';
import { useFeatures } from '@/hooks/useFeatures';
import { CREW_TARGET_SENTENCE, boxState, costSummary, describeFailure, useDevBox, type WorkspaceRetention } from '@/hooks/useDevBox';
import { AdminRole } from '@/types';

export default function DevBoxPage() {
  const features = useFeatures();
  const { hasRole } = useAuth();
  const devBox = useDevBox({ autoLoad: true });
  const { box, cost, policy, resources, phase, failure, timeline, loading, busy, crewTarget, pendingDestination } = devBox;
  const [showSsh, setShowSsh] = useState(false);
  const [releasing, setReleasing] = useState(false);

  const handoffUrl = features.crew_dashboard_origin ? `${features.crew_dashboard_origin}/crew/handoff` : null;
  const state = boxState(box);
  const running = state === 'running';
  const stopped = state === 'stopped';
  const transitioning = state === 'transitioning';
  const isAdmin = hasRole(AdminRole.PLATFORM_ADMIN) || hasRole(AdminRole.ORG_ADMIN);
  const denied = !box && policy !== null && !policy.admission_allowed;
  // A blocked pop-up is rendered as the "Open in new tab" line, not as an error.
  const failureText = failure?.code === 'popup_blocked' ? null : describeFailure(failure);

  const primaryLabel = !box ? 'Provision and open my Dev Box' : stopped ? 'Start and open my Dev Box' : 'Open my Dev Box';
  const primaryAvailable = !loading && !denied && state !== 'failed' && (box !== null || policy?.admission_allowed === true);
  const primaryReason = !handoffUrl ? 'Crew dashboard origin is not configured.' : null;
  const open = () => { if (handoffUrl) void devBox.openBox(handoffUrl); };
  const nextStep = running && crewTarget !== 'unknown' ? CREW_TARGET_SENTENCE[crewTarget] : null;

  const confirmRelease = (retention: WorkspaceRetention) => {
    setReleasing(false);
    void devBox.act('release', retention);
  };

  return <main className="max-w-3xl p-6">
    <h1 className="text-2xl font-semibold">Dev Box</h1>
    <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">
      Your EC2 box for Kiro Crew: one box per owner, running on your organisation's approved Crew template.
      One click starts it, enrolls this host and opens the Crew dashboard.
    </p>

    {loading && <p role="status" className="mt-6 flex items-center gap-2"><Spinner size="sm" /> Checking your Dev Box…</p>}

    {failureText && <div className="mt-6"><Alert variant="error" title="Dev Box request failed">
      <span data-testid="devbox-failure">{failureText}</span>
      {' '}
      {!busy && primaryAvailable && handoffUrl && <Button type="button" size="sm" variant="outline" onClick={open}>Retry</Button>}
    </Alert></div>}

    {!loading && denied && <section aria-label="Dev Box availability"
      className="mt-6 rounded-lg border border-yellow-200 bg-yellow-50 p-4 text-sm text-yellow-800 dark:border-yellow-800 dark:bg-yellow-900/20 dark:text-yellow-300">
      <h2 className="font-medium">Dev Box is not available</h2>
      <p data-testid="policy-denied" className="mt-1">{policy?.reason ?? 'Your organisation has not enabled Dev Box.'}</p>
    </section>}

    {primaryAvailable && <section className="mt-6" aria-label="Open my Dev Box">
      {!box && <p>No Dev Box yet. Provisioning launches a Crew-ready EC2 box and takes a few minutes.</p>}
      <Button type="button" className="mt-3" disabled={busy || !handoffUrl} title={primaryReason ?? undefined}
        aria-describedby={primaryReason || nextStep ? 'open-my-dev-box-reason' : undefined} onClick={open}>{primaryLabel}</Button>
      {(primaryReason || nextStep) && <p id="open-my-dev-box-reason" className="mt-1 text-sm text-gray-600 dark:text-gray-300">{primaryReason ?? nextStep}</p>}
      {pendingDestination && <p className="mt-2 text-sm">The browser blocked the new tab.{' '}
        <a href={pendingDestination} target="_blank" rel="noopener noreferrer" className="underline">Open in new tab</a></p>}
    </section>}

    {!loading && (box || busy || timeline.length > 0) && <>
      {box && <section aria-label="Dev Box actions" className="mt-6 flex flex-wrap gap-2">
        {running && <Button type="button" variant="secondary" aria-expanded={showSsh} onClick={() => setShowSsh(value => !value)}>Connect via SSH</Button>}
        {running && <Button type="button" variant="outline" disabled={busy} onClick={() => void devBox.act('stop')}>Stop</Button>}
        {running && <Button type="button" variant="outline" disabled title="Stop the box first: replacement requires a stopped, verified workspace.">Replace</Button>}
        {stopped && <Button type="button" variant="outline" disabled={busy} onClick={() => void devBox.act('replace')}>Replace</Button>}
        {transitioning && <Button type="button" variant="secondary" disabled={busy} onClick={() => void devBox.refresh()}>Refresh</Button>}
        {(running || stopped || state === 'failed') && <Button type="button" variant="danger" disabled={busy} onClick={() => setReleasing(true)}>Release</Button>}
      </section>}
      {transitioning && box && <p role="status" className="mt-2 text-sm" data-testid="transitioning">
        The controller is moving this box ({box.status}, observed {box.observed_state}{box.desired_state ? `, wanted ${box.desired_state}` : ''}). Actions return once the state is verified.
      </p>}
      <Lifecycle box={box} timeline={timeline} resources={resources} phase={phase} crewTarget={crewTarget} />
      <p className="mt-2 text-sm">{costSummary(cost)}</p>
      {box && showSsh && <ConnectSsh box={box} />}
    </>}

    {isAdmin && (box || policy) && <section aria-label="Release values" className="mt-8 border-t pt-4 text-sm">
      <h2 className="font-semibold">Release values (read-only)</h2>
      <dl className="mt-2 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1">
        <dt>Crew bootstrap mode</dt><dd>{box?.crew_bootstrap ?? 'unknown until a box exists'}</dd>
        <dt>Template</dt><dd>{box?.template ?? '—'}{box?.template_revision != null ? ` (revision ${box.template_revision})` : ''}</dd>
        <dt>Admission</dt><dd>{box ? 'box reserved' : policy?.admission_allowed ? 'allowed' : policy?.reason ?? '—'}</dd>
      </dl>
      <p className="mt-2 text-gray-600 dark:text-gray-300">Image revision, Crew profile revision and model pin are published to SSM by the release
        pipeline and are not exposed by the owner API; read them with the Dev Box runbook.</p>
    </section>}

    <ReleaseDialog isOpen={releasing} busy={busy} onClose={() => setReleasing(false)} onConfirm={confirmRelease} />
  </main>;
}
