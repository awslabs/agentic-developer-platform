/** L5 setup specialization: typed autofill over the host's scoped evidence. */
import { readFileSync } from 'node:fs';
import { TaskControlAdapter } from './control.js';
import { type HostBridge, type InvestigationOutcome, ModelOutcomeUnknownError, ModelRejectedError } from './investigator.js';
import { extractJsonObject, InvalidAgentOutputError } from './report.js';
import { type StartFrame } from './protocol.js';
import { finishSetup, setupOperation } from './setup-execution.js';

import { fields, inspectionWasRejected, validateSetupDocument, type Context, type Document } from "./setup-contract.js";
export { validateSetupDocument } from "./setup-contract.js";
const capabilityGuides: Record<string, string> = {
  investigation: 'incident-response.md',
  release_readiness: 'release-readiness.md',
  release_verification: 'release-verification.md',
};

export async function populateSetup(start: StartFrame, host: HostBridge, control: TaskControlAdapter): Promise<InvestigationOutcome> {
  const supplied = start.inputs?.l5_setup as Context | undefined;
  const context = supplied ? structuredClone(supplied) : undefined;
  if (!context || context.schema_version !== 'l5.setup-autofill.v1' || !fields[context.capability]
    || typeof context.context_id !== 'string' || !Array.isArray(context.evidence) || context.evidence.length > 32
    || context.evidence.some(e => !e || typeof e.id !== 'string' || typeof e.kind !== 'string')) {
    throw new InvalidAgentOutputError('A scoped L5 setup evidence packet is required');
  }
  const skill = readFileSync(new URL('./skills/l5-setup/SKILL.md', import.meta.url), 'utf8');
  const devopsSkill = readFileSync(new URL('./skills/l5-service-devops-agent/SKILL.md', import.meta.url), 'utf8');
  const guide = context.execution?.mode === 'configure_access' ? 'diagnostic-access.md' : capabilityGuides[context.capability];
  const procedure = readFileSync(new URL(`./skills/l5-service-devops-agent/references/${guide}`, import.meta.url), 'utf8');
  const research = [1, 2].includes(context.discovery?.version ?? 0);
  const maxReads = context.discovery?.version === 2 ? context.discovery.max_reads ?? 32 : 8;
  if (!Number.isInteger(maxReads) || maxReads < 8 || maxReads > 64) throw new InvalidAgentOutputError('Invalid setup inspection limit');
  if (context.execution) {
    if (!['configure_and_test', 'configure_access'].includes(context.execution.mode) || !start.tool_grants?.includes('l5_setup.execute') || !host.executeSetup) throw new InvalidAgentOutputError('Setup execution was not admitted');
    const retained = await setupOperation(host, { action: 'status' });
    if (retained.plan?.document) return finishSetup(start, host, control, retained.plan.document, 0, retained);
  }
  if (research && (!start.tool_grants?.includes('l5_setup.inspect') || !host.inspectSetup)) throw new InvalidAgentOutputError('This setup Task requires its prepared Product inspection tool');
  // This agent uses text JSON over a host bridge, so the provider has no native
  // tool definitions. Advertise only capabilities admitted above, and actually
  // load the execution procedure: the model cannot open Markdown links itself.
  const hostCapabilities = {
    inspection: research ? { tool: 'l5_setup.inspect', invocation: 'inspect_response' } : null,
    execution: context.execution ? { tool: 'l5_setup.execute', mode: context.execution.mode, invocation: 'host_after_validated_setup' } : null,
  };
  const executionProcedure = context.execution?.mode === 'configure_and_test'
    ? readFileSync(new URL('./skills/l5-service-devops-agent/references/task-setup.md', import.meta.url), 'utf8') : '';
  const system = `${skill}\n${devopsSkill}\n${procedure}\n${executionProcedure}\n`
    + `Verified host capabilities for this Task: ${JSON.stringify(hostCapabilities)}\n`
    + 'Use only these verified ADP host operations. '
    + (context.execution
      ? 'Return inspection requests or a typed setup document. The host then calls l5_setup.execute to plan, configure, test and verify within the prepared scope and native gates. No execute response is needed. Report readiness only from the host execution result.\n'
      : 'This Task returns editable setup values only; it will not configure or test them.\n')
    + `Return exactly {"schema_version":"l5.setup-autofill.v1","context_id":${JSON.stringify(context.context_id)},"capability":${JSON.stringify(context.capability)},"values":{},"sources":{},"notes":[]}.\n`
    + `Allowed value fields: ${fields[context.capability]!.join(', ')}. Values are strings except scenario_paths and alarm_arns, which are string arrays. Revision fields are full lowercase 40-character Git SHAs. sources maps each returned field to an evidence id. Empty values are omitted.`;
  const researchPrompt = research ? '\nYou can inspect the selected Product through the host. To gather evidence instead of returning final values, return exactly {"inspect":[query,...]} with 1–3 queries. '
    + 'Each query is {"kind":"repository_tree","path":"","offset":0}, {"kind":"repository_file","path":"relative/file","offset":0}, '
    + '{"kind":"deployment","target_id":"candidate evidence id"}, or {"kind":"alarms","target_id":"candidate evidence id"}. '
    + `Use at most ${maxReads} reads across the Task. `
    + (context.discovery?.version === 2 ? 'Also available: {"kind":"repository_search","path":"","query":"path words","offset":0} and {"kind":"reader","target_id":"candidate evidence id"}. Optional working_notes beside inspect is a string of at most 6000 characters. ' : '')
    + 'Inspect at least one relevant repository file when a repository is selected and inspect the selected workload deployment and alarms before final values. '
    + 'Explain concrete discoveries, discrepancies and remaining setup actions in notes.' : '';
  await host.progress(`Reading the selected Product evidence for ${context.capability.replaceAll('_', ' ')}.`, 'evidence_inventory');
  const messages: unknown[] = [{ role: 'user', content: JSON.stringify({ instructions: start.instructions, context }) }];
  const ownerUpdates: string[] = [];
  let turnsRequested = 0;
  let reads = 0;
  const readArtifacts: string[] = [];
  const readKinds = new Set<string>();
  const readTargets = new Set<string>();
  const maxTurns = Math.min(research ? maxReads + 2 : 3, start.limits?.max_turns ?? (research ? 8 : 3));
  let workingNotes = '';
  for (let turn = 0; turn < maxTurns; turn++) {
    let document: Document;
    control.throwIfCancelled();
    const updates = control.takeUnconsumed();
    for (const update of updates) { ownerUpdates.push(update.text); messages.push({ role: 'user', content: update.text }); }
    if (updates.length) await host.progress('Applying your additional setup instructions.', 'analysis');
    if (research && turn === maxTurns - 1) messages.push({ role: 'user', content: 'This is the final model turn. Return your typed setup document using the observations already collected, with unresolved gaps in notes. Do not request more reads.' });
    await host.progress(turn ? 'Updating the typed setup values.' : 'Matching selected Product evidence to setup fields.', 'analysis');
    if (Buffer.byteLength(JSON.stringify({ system: system + researchPrompt, messages }), 'utf8') > 57000) {
      if (!workingNotes) throw new InvalidAgentOutputError('The setup evidence window is full; return working_notes before collecting more evidence');
      const latest = messages.slice(-3);
      messages.splice(1, messages.length - 1, { role: 'user', content: JSON.stringify({ owner_updates: ownerUpdates, working_notes: workingNotes, evidence_index: context.evidence.map(e => ({ id: e.id, kind: e.kind, ...(e.kind === 'repository_file' ? { value: { ...(e.value as Record<string, unknown>), content: undefined } } : { value: e.value }) })) }) }, ...latest);
      if (Buffer.byteLength(JSON.stringify(messages), 'utf8') > 48000) throw new InvalidAgentOutputError('Setup evidence metadata exceeds the bounded model window');
    }
    const result = await host.model({ system: system + researchPrompt, messages, maxTokens: Math.min(3000, start.limits?.max_output_tokens_per_turn ?? 3000), ...(updates.at(-1)?.turn_id ? { turnId: updates.at(-1)!.turn_id } : {}) });
    turnsRequested++;
    control.throwIfCancelled();
    if (result.status === 'unknown') throw new ModelOutcomeUnknownError();
    if (result.status === 'rejected') throw new ModelRejectedError(result.code, result.message);
    // Replay the original provider blocks, not reserialized application JSON.
    // Signed state is opaque transport data and never a progress/report field.
    // Retain malformed application output too, so corrections have context.
    messages.push({ role: 'assistant', content: result.content ?? result.text });
    let raw: Record<string, unknown>;
    try { raw = extractJsonObject(result.text) as Record<string, unknown>; }
    catch (error) {
      if (turn === maxTurns - 1) throw error;
      messages.push({ role: 'user', content: 'Return one valid JSON object: an inspection request or the typed setup document.' });
      continue;
    }
    if (research && Object.keys(raw).every(k => ['inspect', 'working_notes'].includes(k)) && Array.isArray(raw.inspect)) {
      if (raw.working_notes !== undefined) {
        if (typeof raw.working_notes !== 'string' || raw.working_notes.length > 6000) throw new InvalidAgentOutputError('Invalid setup working notes');
        workingNotes = raw.working_notes;
      }
      if (!raw.inspect.length || raw.inspect.length > 3 || reads + raw.inspect.length > maxReads || turn === maxTurns - 1) {
        messages.push({ role: 'user', content: 'The read limit or final model turn has been reached. Return the evidenced values and explain any unresolved gaps.' });
        continue;
      }
      for (const query of raw.inspect) {
        if (!query || typeof query !== 'object' || Array.isArray(query)
          || !['repository_tree', 'repository_file', 'repository_search', 'deployment', 'alarms', 'reader'].includes(String(query.kind))) {
          throw new InvalidAgentOutputError('Invalid setup inspection request');
        }
        control.throwIfCancelled();
        await host.progress(query.kind === 'repository_tree' ? `Inspecting repository directory ${String(query.path || '/')}.`
          : query.kind === 'repository_file' ? `Reading ${String(query.path)} from the selected repository commit.`
          : query.kind === 'repository_search' ? `Finding deployment files matching ${String(query.query)}.`
          : query.kind === 'reader' ? 'Verifying the AWS reader and supported telemetry APIs.'
          : query.kind === 'deployment' ? 'Checking the selected workload in the connected AWS account.' : 'Checking CloudWatch alarms for the selected workload.', 'evidence_inventory');
        const observed = await host.inspectSetup!(query);
        reads++;
        control.throwIfCancelled();
        if (observed.artifact_id) readArtifacts.push(observed.artifact_id);
        messages.push({ role: 'user', content: JSON.stringify({ inspection: query, observed }) });
        if (inspectionWasRejected(observed.evidence)) continue;
        readKinds.add(String(query.kind));
        if (query.target_id) readTargets.add(`${query.kind}:${query.target_id}`);
        for (const item of observed.evidence) if (!context.evidence.some(e => e.id === item.id)) context.evidence.push(item);
      }
      continue;
    }
    try {
      if (research && ((context.evidence.some(e => e.kind === 'repository') && !readKinds.has('repository_file'))
        || (context.evidence.some(e => e.kind === 'investigation_target') && (!readKinds.has('deployment') || !readKinds.has('alarms') || context.discovery?.version === 2 && !readKinds.has('reader'))))) {
        throw new InvalidAgentOutputError('Read the selected repository, deployment and alarm evidence before returning setup');
      }
      document = validateSetupDocument(raw, context);
      if (research && Object.keys(document.values).length) {
        const target = document.sources.resource_arn;
        if (!readTargets.has(`deployment:${target}`) || !readTargets.has(`alarms:${target}`)) {
          throw new InvalidAgentOutputError('The returned workload must be the inspected workload');
        }
      }
    }
    catch (error) {
      if (turn === maxTurns - 1) throw error;
      messages.push({ role: 'user', content: research ? 'Complete the repository-file, deployment and alarm reads first. Then return typed values citing one complete workload candidate, with discoveries and gaps in notes.' : 'The result did not match the typed setup contract. Correct it using the supplied field types and evidence identifiers.' });
      continue;
    }
    if (control.hasUnconsumedInput()) continue;
    await host.progress(`${Object.keys(document.values).length} setup fields found. Returning editable values with their sources.`, 'synthesis');
    control.throwIfCancelled();
    if (control.hasUnconsumedInput()) continue;
    if (context.execution) return finishSetup(start, host, control, document as unknown as Record<string, unknown>, turnsRequested);
    control.closeAdmission();
    return { turnsRequested, askedForClarification: false, report: {
    summary: 'Setup values are available to edit. Activation and execution remain subject to the selected capability’s existing checks.',
    findings: [], uncertainties: document.notes, recommendations: ['Review the populated form and save the desired setup values.'],
    evidence_refs: [{ ref: 'inputs.l5_setup', source: 'inputs' }, ...readArtifacts.map(id => ({ ref: id, source: 'artifact' as const, artifact_id: id }))],
    documents: [{ name: 'setup-autofill.json', media_type: 'application/json', content: JSON.stringify(document) }],
    } };
  }
  throw new InvalidAgentOutputError('The setup turn limit was reached with unfinished corrections or follow-up instructions');
}
