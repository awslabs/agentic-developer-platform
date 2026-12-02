import { useEffect, useState } from 'react';
import { consentScopeMatches, listOwnerGrants } from '@/services/l5OwnerConsent';
import { saveDevOpsConfiguration, type DevOpsBinding, type DevOpsConfiguration, type Versioned } from '@/services/l5Services';
import OperationalReviewCard from './OperationalReviewCard';

export default function DevOpsOperationalSetup({ productId, projectId, configuration, binding, refreshKey,
  onSaved, onManageAccess, onViewRun }: {
  productId: string; projectId: string; configuration: Versioned<DevOpsConfiguration>;
  binding: DevOpsBinding | null; refreshKey: number; onSaved: () => Promise<void>;
  onManageAccess: () => void; onViewRun?: (runId: string) => void;
}) {
  const [authorized, setAuthorized] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const saved = configuration.value;
  const enabled = saved.settings.enabled && saved.settings.capabilities.includes('prevention')
    && saved.settings.devops.operational_review?.mode === 'read_only'
    && saved.settings.devops.operational_review?.schedule_mode === 'bounded_once';
  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    setAuthorized(false);
    if (!binding || !enabled) return;
    void listOwnerGrants(productId, projectId, 'devops').then(page => {
      if (cancelled || page.items.some(item => !consentScopeMatches(item, saved))) return;
      const grant = page.items.find(item => {
        const scope = item.execution_scope;
        return scope && consentScopeMatches(scope, saved) && !scope.purpose && !scope.control_action
          && scope.configuration_id === saved.configuration_id && scope.configuration_revision === saved.revision
          && scope.configuration_hash === saved.hash && scope.created_by === saved.scope.owner_id
          && scope.binding_id === binding.binding_id && scope.binding_generation === binding.generation
          && item.service_id === 'l5-devops-worker' && scope.service_id === 'l5-devops-worker'
          && item.active && !item.revoked_at && Date.parse(item.expires_at) > Date.now()
          && item.operations.includes('credential:session') && scope.operations.includes('credential:session')
          && item.capabilities.includes('prevention') && scope.capabilities.includes('prevention');
      });
      if (grant) {
        setAuthorized(true);
        timer = setTimeout(() => setAuthorized(false), Math.max(0, Date.parse(grant.expires_at) - Date.now()));
      }
    }).catch(() => { if (!cancelled) setError('Current operational review access could not be checked. Review access and refresh.'); });
    return () => { cancelled = true; if (timer) clearTimeout(timer); };
  }, [productId, projectId, binding, enabled, saved, refreshKey]);

  const enable = async () => {
    setSaving(true); setError('');
    try {
      await saveDevOpsConfiguration(productId, projectId, {
        capabilities: [...new Set([...saved.settings.capabilities, 'prevention' as const])],
        devops: { ...saved.settings.devops, operational_review: { mode: 'read_only', schedule_mode: 'bounded_once' } },
      }, configuration.etag);
      await onSaved();
    } catch (cause) { setError(cause instanceof Error ? cause.message : 'Operational review setup could not be saved.'); }
    finally { setSaving(false); }
  };
  const triggers = saved.settings.devops.trigger_policies as { capability?: string; kind?: string; resource_refs?: { record_id: string }[] }[];
  const workload = triggers.find(item => item.capability === 'investigation' && item.kind === 'manual');
  return <>
    {error && <p role="alert">{error}</p>}
    <fieldset disabled={saving} className="devops-capability-fields">
      <OperationalReviewCard productId={productId} projectId={projectId} bindingId={binding?.binding_id ?? null}
        revision={saved.revision} etag={configuration.etag} resourceArns={workload?.resource_refs?.map(item => item.record_id) ?? []}
        enabled={enabled} authorized={authorized} onEnable={() => void enable()} onAuthorize={onManageAccess}
        onViewRun={onViewRun ? run => onViewRun(run.run_id) : undefined} />
    </fieldset>
  </>;
}
