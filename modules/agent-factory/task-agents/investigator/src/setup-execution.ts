/** Continue one retained setup operation, without another agent or model polling. */
import type { HostBridge, InvestigationOutcome } from './investigator.js';
import { InvalidAgentOutputError } from './report.js';
import { TaskControlAdapter } from './control.js';
import type { StartFrame } from './protocol.js';

type Journal = { phase: string; plan?: { document: Record<string, unknown> }; error?: { code?: string; retryable?: boolean }; stopped?: boolean; message?: string; run_id?: string; result_id?: string; [key: string]: unknown };
export async function setupOperation(host: HostBridge, payload: Record<string, unknown>): Promise<Journal> {
  if (!host.executeSetup) throw new InvalidAgentOutputError('The authorized setup execution tool is unavailable');
  const result = await host.executeSetup(payload);
  const value = result.evidence.find(e => e.kind === 'setup_execution')?.value as Journal | undefined;
  if (!value || typeof value.phase !== 'string') throw new InvalidAgentOutputError('Setup operation returned no retained stage');
  return value;
}

export async function finishSetup(start: StartFrame, host: HostBridge, control: TaskControlAdapter,
  document: Record<string, unknown>, turnsRequested: number, resume?: Journal): Promise<InvestigationOutcome> {
  control.throwIfCancelled();
  let journal = resume ?? await setupOperation(host, { action: 'plan', document });
  const context = start.inputs!.l5_setup as { execution: { mode: string; expires_at: string } };
  const deadline = Math.min(Date.parse(context.execution.expires_at), Date.parse(start.limits?.deadline_at ?? context.execution.expires_at));
  let last = '';
  // A recovered process rechecks its retained phase once. Native gates are
  // evaluated again by the backend; stopped plans cannot resume this way.
  let recovering = Boolean(resume);
  while (journal.phase !== 'ready' && !journal.stopped) {
    control.throwIfCancelled();
    // Follow-ups may change the desired setup. Never advance the frozen plan
    // while silently discarding instructions received after discovery.
    if (control.hasUnconsumedInput()) {
      while (control.hasUnconsumedInput()) control.takeUnconsumed();
      journal = await setupOperation(host, { action: 'stop' });
      await host.progress('Your update was received. Further setup steps have stopped because the execution plan was already fixed. Completed steps are retained; edit the setup before submitting a new request.', 'analysis');
      break;
    }
    if (journal.error && !journal.error.retryable && !recovering) break;
    recovering = false;
    if (Date.now() >= deadline - 15000) {
      journal = { ...journal, error: { code: 'setup_verification_deadline_reached' } };
      break;
    }
    const update = journal.error ? `Reconciling ${journal.phase}: ${journal.error.code}. Completed steps will not be repeated.` : journal.message || ({ validating: 'Validating discovered setup.', configuring: 'Saving the selected alarm routing.',
      authorizing: 'Applying the setup request’s bounded investigation authorization.', testing: 'Testing one controlled alarm transition.',
      verifying: 'Waiting for AWS investigation results.' } as Record<string, string>)[journal.phase] || journal.phase;
    if (last !== update) { await host.progress(update, 'analysis'); last = update; }
    if (journal.phase === 'verifying' || journal.pending || journal.error?.retryable) {
      for (let i = 0; i < 5; i++) { await new Promise(resolve => setTimeout(resolve, 1000)); control.throwIfCancelled(); }
    }
    journal = await setupOperation(host, { action: 'advance' });
  }
  control.throwIfCancelled();
  // Input may have arrived with the final readback. Acknowledge it explicitly;
  // never leave a delivered command silently unconsumed at finalization.
  if (control.hasUnconsumedInput()) {
    while (control.hasUnconsumedInput()) control.takeUnconsumed();
    await host.progress('Your update arrived after the last setup step. It has not changed the saved setup; edit the fields for a new request.', 'analysis');
  }
  const ready = journal.phase === 'ready';
  const summary = ready && context.execution.mode === 'configure_access' ? 'Workload reader and selected diagnostic access were verified. No investigation was started.'
    : ready ? 'Automatic investigation setup is ready. The controlled alarm, native report and registered findings were verified.'
    : `Setup needs attention at ${journal.phase}: ${journal.error?.code || 'verification incomplete'}. Completed steps are retained.`;
  await host.progress(summary, 'synthesis');
  control.throwIfCancelled();
  control.closeAdmission();
  return { turnsRequested, askedForClarification: false, report: {
    summary, findings: [], uncertainties: ready ? [] : [summary], recommendations: [],
    evidence_refs: [{ ref: 'inputs.l5_setup', source: 'inputs' }],
    documents: [
      { name: 'setup-autofill.json', media_type: 'application/json', content: JSON.stringify(document) },
      { name: 'setup-execution.json', media_type: 'application/json', content: JSON.stringify(journal) },
    ],
  } };
}
