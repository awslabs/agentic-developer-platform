import { ReleaseForm } from './DevOpsReleaseSetup';
import type { SecurityOptions, SecuritySettings } from '@/services/l5Services';
import type { RecordReference } from '@/services/products';
import type { SecuritySetupCapability, SetupDocument, SetupTask, SetupValues } from '@/services/l5SetupAgent';

export interface SecurityAutofill {
  connection?: RecordReference;
  region?: string;
  source?: RecordReference;
  branch?: RecordReference;
  continuum?: SecuritySettings['continuum'];
}
interface Props {
  productId: string; projectId: string; tenantId: string; capability: SecuritySetupCapability;
  options: SecurityOptions; current: SecurityAutofill;
  onPopulate: (values: SecurityAutofill) => boolean;
}
const sameRef = (a: RecordReference, b: RecordReference) =>
  (['tenant_id', 'project_id', 'source_connection_id', 'record_type', 'record_id', 'record_revision'] as const).every(k => a[k] === b[k]);

export default function SecuritySetupAgent({ productId, projectId, tenantId, capability, options, current, onPopulate }: Props) {
  const values: SetupValues = {
    ...(current.connection ? { connection_id: current.connection.record_id } : {}),
    ...(current.region ? { region: current.region } : {}),
    ...(capability !== 'threat_model' && current.branch?.record_revision ? { branch: current.branch.record_revision } : {}),
    ...(capability === 'vulnerability_remediation' && current.continuum ? {
      integration_id: current.continuum.integration_ref.record_id,
      integration_created_at: current.continuum.integration_ref.record_revision,
      source_bucket: current.continuum.source_bucket,
    } : {}),
  };

  function populate(document: SetupDocument, task: SetupTask): boolean {
    const evidence = [...task.request.inputs.l5_setup.evidence, ...(task.discovery_evidence || [])];
    const source = (field: string) => evidence.find(e => e.id === document.sources[field])?.value;
    const target = source('connection_id')?.reference as RecordReference | undefined;
    const input = source('source_id')?.reference as RecordReference | undefined;
    if (target && !options.connections.some(ref => sameRef(ref, target)) || input && !options.sources.some(ref => sameRef(ref, input))) {
      throw new Error('Product sources changed. Reload setup before using the agent result.');
    }
    const patch: SecurityAutofill = {};
    // Autofill only empty fields. A user choice, including edits during a Task,
    // always wins. Selecting another source in the agent card cannot overwrite it.
    if (!current.connection && target) patch.connection = target;
    const connection = current.connection || target;
    const exactTarget = target && connection && sameRef(connection, target);
    if (!current.region && exactTarget && typeof document.values.region === 'string') patch.region = document.values.region;
    if (!current.source && input) patch.source = input;
    if (capability !== 'threat_model' && source('source_id')?.branch_selection_supported !== false
      && !current.branch?.record_revision && input && typeof document.values.branch === 'string'
      && (!current.source || sameRef(current.source, input))) {
      patch.branch = { ...input, record_type: 'repository_branch', record_revision: document.values.branch };
    }
    const integration = source('integration_id')?.reference as RecordReference | undefined;
    if (!current.continuum && exactTarget && (!current.region || current.region === document.values.region)
      && integration && typeof document.values.source_bucket === 'string') {
      patch.continuum = { integration_ref: integration, source_bucket: document.values.source_bucket };
    }
    return Object.keys(patch).length ? onPopulate(patch) : false;
  }

  return <ReleaseForm productId={productId} projectId={projectId} tenantId={tenantId} capability={capability}
    security={{ values, onAutofill: populate, selection: choices => {
      const selectedSource = current.branch || current.source;
      const repository = choices.find(o => o.kind === 'repository' && o.connection_id === selectedSource?.source_connection_id
        && (o.native_id === selectedSource?.record_id
          || selectedSource?.record_type === 'document' && selectedSource.record_id.startsWith(o.native_id + ':')));
      const targets = choices.filter(o => o.kind === 'environment' && o.connection_id === current.connection?.record_id
        && (!current.region || o.region === current.region));
      if (!repository && targets.length !== 1) return undefined;
      return {
        repository_binding_id: repository?.binding_id ?? (capability === 'threat_model' ? null : ''),
        repository_branch: current.branch?.record_revision || null,
        environment_binding_id: targets.length === 1 ? targets[0].binding_id : '',
      };
    } }} />;
}
