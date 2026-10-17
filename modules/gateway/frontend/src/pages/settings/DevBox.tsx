/**
 * Settings → Dev Box — Issue #8094.
 *
 * Owner view of the one canonical EC2 Crew box: provision it, watch the lifecycle,
 * open the Crew dashboard, connect over SSH, stop/start/replace/release. All data
 * flows through `useDevBox`, the same hook the chat's "Open my EC2 Crew" action uses.
 *
 * States, top to bottom in the render:
 *   loading          → spinner
 *   policy denied    → one sentence from GET /cloud-desktops/policy, nothing clickable
 *   no box, admitted → Provision (primary)
 *   provisioning     → Lifecycle timeline + live phase
 *   box present      → actions derived from boxState(status, observed_state, desired_state):
 *                        running        Open dashboard / Connect via SSH / Stop / Replace (disabled: the API
 *                                       requires a stopped, verified workspace) / Release
 *                        stopped        Start / Replace / Release
 *                        transitioning  (requested launch, replace in flight, start/stop not yet observed)
 *                                       no state-changing buttons — lifecycle + Refresh only
 *                        failed         Release only
 *                      Start is never offered while the box is running or an operation is in flight.
 *                      Primary call-to-action: Provision when there is no box; afterwards whatever the
 *                      lifecycle needs next (enrollment while running-but-not-enrolled, then Open dashboard).
 *   failure          → named from the operation's error_class / progress, never raw JSON
 */
import { useState } from 'react';
import { Alert } from '@/components/ui/Alert';
import { Button } from '@/components/ui/Button';
import { Spinner } from '@/components/ui/Spinner';
import ConnectSsh from '@/components/devbox/ConnectSsh';
import Lifecycle from '@/components/devbox/Lifecycle';
import ReleaseDialog from '@/components/devbox/ReleaseDialog';
import CrewHostEnrollment from '@/components/chat/CrewHostEnrollment';
import { useAuth } from '@/hooks/useAuth';
import { useFeatures } from '@/hooks/useFeatures';
import { CREW_TARGET_SENTENCE, boxState, costSummary, describeFailure, useDevBox, type WorkspaceRetention } from '@/hooks/useDevBox';
import { AdminRole } from '@/types';

export default function DevBoxPage() {
  const features = useFeatures();
  const { hasRole } = useAuth();
  const devBox = useDevBox({ autoLoad: true });
  const { box, cost, policy, resources, phase, failure, timeline, loading, busy, crewTarget, pendingDestination, enrollmentRequired } = devBox;
  const [showSsh, setShowSsh] = useState(false);
  const [releasing, setReleasing] = useState(false);

  const handoffUrl = features.crew_dashboard_origin ? `${features.crew_dashboard_origin}/crew/handoff` : null;
  const state = boxState(box);
  const running = state === 'running';
  const stopped = state === 'stopped';
  const transitioning = state === 'transitioning';
  const isAdmin = hasRole(AdminRole.PLATFORM_ADMIN) || hasRole(AdminRole.ORG_ADMIN);
  // The enrollment step renders the crew_target_missing state in words; do not also show it as an error.
  // Likewise a blocked pop-up is rendered as the "Open in new tab" line, not as an error.
  const failureText = (failure?.code === 'crew_target_missing' && enrollmentRequired) || failure?.code === 'popup_blocked' ? null : describeFailure(failure);
  const dashboardReady = running && crewTarget === 'ready' && Boolean(handoffUrl);
  const dashboardReason = !handoffUrl ? 'Crew dashboard origin is not configured.'
    : crewTarget === 'ready' ? null
    : crewTarget === 'unknown' ? 'Checking whether Crew is ready on this host…'
    : CREW_TARGET_SENTENCE[crewTarget];

  const confirmRelease = (retention: WorkspaceRetention) => {
    setReleasing(false);
    void devBox.act('release', retention);
  };

  return <main className="max-w-3xl p-6">
    <h1 className="text-2xl font-semibold">Dev Box</h1>
    <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">
      Your EC2 box for Kiro Crew: one box per owner, running on your organisation's approved Crew template.
    </p>

    {loading && <p role="status" className="mt-6 flex items-center gap-2"><Spinner size="sm" /> Checking your Dev Box…</p>}

    {failureText && <div className="mt-6"><Alert variant="error" title="Dev Box request failed">
      <span data-testid="devbox-failure">{failureText}</span>
      {' '}
      {!busy && !box && policy?.admission_allowed && <Button type="button" size="sm" variant="outline" onClick={() => void devBox.provision()}>Retry</Button>}
    </Alert></div>}

    {!loading && !box && policy && !policy.admission_allowed && <section aria-label="Dev Box availability"
      className="mt-6 rounded-lg border border-yellow-200 bg-yellow-50 p-4 text-sm text-yellow-800 dark:border-yellow-800 dark:bg-yellow-900/20 dark:text-yellow-300">
      <h2 className="font-medium">Dev Box is not available</h2>
      <p data-testid="policy-denied" className="mt-1">{policy.reason ?? 'Your organisation has not enabled Dev Box.'}</p>
    </section>}

    {!loading && !box && policy?.admission_allowed && !busy && <section className="mt-6" aria-label="Provision">
      <p>No Dev Box yet. Provisioning launches a Crew-ready EC2 box and takes a few minutes.</p>
      <Button type="button" className="mt-3" onClick={() => void devBox.provision()}>Provision my Dev Box</Button>
    </section>}

    {!loading && (box || busy || timeline.length > 0) && <>
      {box && <section aria-label="Dev Box actions" className="mt-6 flex flex-wrap gap-2">
        {running && <Button type="button" variant={dashboardReady ? 'primary' : 'outline'} disabled={busy || !dashboardReady} title={dashboardReason ?? undefined}
          aria-describedby={dashboardReason ? 'open-dashboard-reason' : undefined}
          onClick={() => { if (handoffUrl) void devBox.openDashboard(handoffUrl); }}>Open dashboard</Button>}
        {running && <Button type="button" variant="secondary" aria-expanded={showSsh} onClick={() => setShowSsh(value => !value)}>Connect via SSH</Button>}
        {running && <Button type="button" variant="outline" disabled={busy} onClick={() => void devBox.act('stop')}>Stop</Button>}
        {running && <Button type="button" variant="outline" disabled title="Stop the box first: replacement requires a stopped, verified workspace.">Replace</Button>}
        {stopped && <Button type="button" disabled={busy} onClick={() => void devBox.act('start')}>Start</Button>}
        {stopped && <Button type="button" variant="outline" disabled={busy} onClick={() => void devBox.act('replace')}>Replace</Button>}
        {transitioning && <Button type="button" variant="secondary" disabled={busy} onClick={() => void devBox.refresh()}>Refresh</Button>}
        {(running || stopped || state === 'failed') && <Button type="button" variant="danger" disabled={busy} onClick={() => setReleasing(true)}>Release</Button>}
      </section>}
      {transitioning && box && <p role="status" className="mt-2 text-sm" data-testid="transitioning">
        The controller is moving this box ({box.status}, observed {box.observed_state}{box.desired_state ? `, wanted ${box.desired_state}` : ''}). Actions return once the state is verified.
      </p>}
      {running && dashboardReason && <p id="open-dashboard-reason" className="mt-1 text-sm text-gray-600 dark:text-gray-300">{dashboardReason}</p>}
      {pendingDestination && <p className="mt-2 text-sm">The browser blocked the new tab.{' '}
        <a href={pendingDestination} target="_blank" rel="noopener noreferrer" className="underline">Open in new tab</a></p>}
      {enrollmentRequired && box && <section aria-label="Enroll this host" className="mt-6 rounded-lg border border-blue-200 bg-blue-50 p-4 text-sm dark:border-blue-800 dark:bg-blue-900/20">
        <h2 className="font-semibold">Enroll this host</h2>
        <p className="mt-1" data-testid="enrollment-state">{CREW_TARGET_SENTENCE.crew_target_missing}</p>
        <CrewHostEnrollment onSubmitted={() => void devBox.provision()} />
        <Button type="button" size="sm" variant="outline" className="mt-2" disabled={busy} onClick={() => void devBox.recheckTarget()}>Check again</Button>
      </section>}
      {running && crewTarget === 'lease_fenced' && <p role="status" className="mt-2 text-sm" data-testid="lease-fenced">{CREW_TARGET_SENTENCE.lease_fenced}{' '}
        <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void devBox.recheckTarget()}>Check again</Button></p>}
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
