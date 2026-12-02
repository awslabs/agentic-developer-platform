/** Domain output adapter for the shared SDK session; no model loop or credentials. */
import { fields, securityFields, inspectionWasRejected, validateSetupDocument } from './task-contracts/setup-contract.js';
import { isDeepStrictEqual } from 'node:util';

export class SetupTask {
  constructor(start, tools) {
    this.context = structuredClone(start.inputs?.l5_setup);
    const c = this.context;
    if (!c || c.schema_version !== 'l5.setup-autofill.v1' || !fields[c.capability]
      || typeof c.context_id !== 'string' || !Array.isArray(c.evidence) || c.evidence.length > 32
      || c.evidence.some(e => !e || typeof e.id !== 'string' || typeof e.kind !== 'string')) throw new Error('Invalid setup context');
    if (securityFields[c.capability] && (c.service_id !== 'security' || c.discovery?.version !== 3 || c.execution)) throw new Error('Invalid Security setup admission');
    if (c.discovery && !tools.some(t => t.permission === 'l5_setup.inspect')) throw new Error('Prepared setup inspection missing');
    if (c.execution && (!['configure_and_test', 'configure_access'].includes(c.execution.mode) || !tools.some(t => t.permission === 'l5_setup.execute'))) throw new Error('Prepared setup execution missing');
    this.reads = new Set();
    if (c.continuation) {
      // This context is issued by the protected Product continuation endpoint
      // and checked against its stored request at Task admission. It carries
      // the original confirmed discovery, never a model-supplied skip flag.
      const prior = c.continuation;
      if (!c.execution || prior.contract !== 'l5.setup-continuation.v1' || !['discovering', 'configuring', 'ready'].includes(prior.phase)
        || !/^tsk_[0-9a-f-]{36}$/.test(prior.prior_task_id) || !Array.isArray(prior.completed_reads)
        || !prior.completed_reads.length || prior.completed_reads.length > 64) throw new Error('Invalid setup continuation');
      validateSetupDocument(prior.document, c);
      for (const read of prior.completed_reads) {
        if (!read || !['repository_tree', 'repository_file', 'repository_search', 'deployment', 'alarms', 'reader'].includes(read.kind)
          || read.target_id != null && !c.evidence.some(e => e.id === read.target_id && e.kind === 'investigation_target')) throw new Error('Invalid retained setup read');
        this.reads.add(`${read.kind}:${read.target_id ?? ''}`);
      }
    }
    this.artifacts = new Set();
    this.journal = undefined;
  }
  contract() {
    const c = this.context;
    return {
      instruction: 'Return only this typed setup document, without fences. Use native functions for inspection and authorized execution. Each source is an exact setup evidence ID. Omit unknown values; describe concrete gaps in notes. Final notes may describe observed outcomes; the report retains the original executed document separately and never changes its values or sources. Do not return an investigator report or legacy inspect JSON.',
      shape: { schema_version: c.schema_version, context_id: c.context_id, capability: c.capability, values: {}, sources: {}, notes: [] },
      fields: fields[c.capability],
      types: 'Values are strings except alarm_arns and scenario_paths, which are string arrays. Revisions are full lowercase 40-character Git SHAs.',
      inspection: c.service_id === 'security' ? 'Use repository_tree, repository_search and repository_file for the selected immutable source, plus security_configuration (no arguments besides kind) to read current Product Security setup. Do not use DevOps deployment/alarms/reader inspections. Read a relevant repository file when selected and read security_configuration before returning values. This Task has no scan or setup execution tool.' : 'Inspection kind is repository_tree, repository_file, repository_search, deployment, alarms or reader. investigation_target is an evidence kind, not an operation. A setup_inspection_validation receipt with valid=false and reads_performed=false permits correction in this Task; it adds no discovery evidence. Existing evidence does not need a separate fetch by its kind.',
      sources: c.service_id === 'security' ? 'Every value must match its exact evidence: connection_id/region from security_target; source_id from one security_source of the selected capability/repository; all three integration fields from one continuum_integration. branch/head_revision must equal the selected repository. Preserve user selections. Saved configuration is not fresh AWS verification.' : 'Map every returned value field to ONE exact evidence ID string, for example {"resource_arn":"saved_workload"}. Use the same complete investigation_target candidate ID for binding_id, workload_kind, resource_arn, telemetry_arn, reader_mode and any role_arn. Omit role_arn if absent from that candidate. Cite alarm_arns with its complete workload_alarms evidence ID. Put supporting citations and explanation in notes, not arrays in sources.',
      execution: c.continuation?.phase === 'ready' ? 'Read the completed setup with l5_setup.execute action=run and continuation.document, then return that document. The host permits journal reads only. Do not repeat discovery, configuration or the alarm test; the original Task history and completed operations remain intact.'
        : c.continuation ? `Continue the saved ${c.continuation.phase === 'discovering' ? 'setup' : 'configuration'} phase: call l5_setup.execute action=run with continuation.document. Completed discovery is retained; the host refreshes expired reader verification before planning. Keep that document unchanged and follow the current host journal to ready or a native stop; a continuation is not evidence of completed execution.`
        : c.execution ? 'After discovery, call l5_setup.execute action=run with the document. A setup_document_validation receipt with valid=false and changes_made=false means no plan was created: correct the candidate and call run again in this Task. Continue the identical document if pending or a plan exists. Return final values only after ready, a stopped/non-retryable native gate, or deadline. Do not change the frozen plan or retry a non-retryable gate.' : 'Populate editable fields only.',
    };
  }
  observe(permission, args, content) {
    if (!permission.startsWith('l5_setup.')) return;
    const receipt = JSON.parse(content);
    if (!Array.isArray(receipt.result?.evidence) || !receipt.artifact?.artifact_id) throw new Error('Setup evidence receipt missing');
    this.artifacts.add(receipt.artifact.artifact_id);
    if (permission === 'l5_setup.inspect' && inspectionWasRejected(receipt.result.evidence)) return;
    for (const item of receipt.result.evidence) {
      if (!item || typeof item.id !== 'string' || typeof item.kind !== 'string') throw new Error('Invalid observed setup evidence');
      if (permission === 'l5_setup.execute') {
        if (item.kind === 'setup_execution') {
          if (typeof item.value?.phase !== 'string') throw new Error('Invalid setup execution phase');
          this.journal = structuredClone(item.value);
        }
      } else if (!this.context.evidence.some(e => e.id === item.id)) this.context.evidence.push(structuredClone(item));
    }
    if (permission === 'l5_setup.inspect') this.reads.add(`${args.kind}:${args.target_id ?? ''}`);
  }
  report(raw) {
    const c = this.context;
    const document = validateSetupDocument(JSON.parse(raw), c);
    let executedDocument = document;
    if (c.discovery) {
      if (c.evidence.some(e => e.kind === 'repository') && !this.reads.has('repository_file:')) throw new Error('Read relevant repository code first');
      if (c.service_id === 'security' && !this.reads.has('security_configuration:')) throw new Error('Read current Security setup first');
      const target = document.sources.resource_arn;
      const candidates = target ? [target] : c.evidence.filter(e => e.kind === 'investigation_target').map(e => e.id);
      if (candidates.length && !candidates.some(id => ['deployment', 'alarms', ...(c.discovery.version === 2 ? ['reader'] : [])]
        .every(kind => this.reads.has(`${kind}:${id}`)))) throw new Error('Inspect deployment, alarms and reader for the returned workload');
    }
    if (c.execution) {
      if (!this.journal || this.journal.pending || this.journal.error?.retryable) throw new Error('Continue the retained setup operation before completing');
      if (this.journal.plan?.document) {
        const frozen = validateSetupDocument(this.journal.plan.document, c);
        // Notes describe observations, not execution inputs. The final model
        // can report a verified outcome without rewriting the executed plan.
        // Every other field, including evidence provenance, remains exact.
        const { notes: _originalNotes, ...planned } = frozen;
        const { notes: _finalNotes, ...returned } = document;
        if (!isDeepStrictEqual(planned, returned)) throw new Error('Setup plan differs');
        executedDocument = frozen;
      }
      if (!['ready'].includes(this.journal.phase) && !this.journal.stopped && !this.journal.error) throw new Error('Setup verification incomplete');
    }
    const ready = this.journal?.phase === 'ready' && !this.journal.error && !this.journal.stopped;
    const summary = ready && c.execution?.mode === 'configure_access' ? 'Workload reader and selected diagnostic access were verified. No investigation was started.' : ready ? 'Automatic investigation setup is ready. The controlled alarm, native report and registered findings were verified.'
      : c.execution ? `Setup needs attention at ${this.journal.phase}: ${this.journal.error?.code || 'stopped'}. Completed steps are retained.`
      : 'Setup values are available to edit. Activation and execution remain subject to the selected capability’s existing checks.';
    return { summary, findings: [], uncertainties: [...document.notes, ...(c.execution && !ready ? [summary] : [])],
      recommendations: c.execution ? [] : ['Review the populated form and save the desired setup values.'],
      evidence_refs: [{ ref: 'inputs.l5_setup', source: 'inputs' }, ...[...this.artifacts].map(id => ({ ref: id, source: 'artifact', artifact_id: id }))],
      documents: [{ name: 'setup-autofill.json', media_type: 'application/json', content: JSON.stringify(executedDocument) },
        ...(this.journal ? [{ name: 'setup-execution.json', media_type: 'application/json', content: JSON.stringify(this.journal) }] : [])],
    };
  }
}
