import { useEffect, useRef, useState } from 'react';
import { getSecurityConfiguration, getSecurityRemediationAutomation, saveSecurityConfiguration,
  type SecurityConfiguration, type SecurityRemediationAutomation, type Versioned } from '@/services/l5Services';

const reasons: Record<string, string> = {
  remediation_automation_disabled: 'Automatic remediation was turned off before this Task started.',
  remediation_automation_expired: 'The automatic start window expired. Review the findings and start remediation manually.',
  remediation_automation_preferences_changed: 'The delivery settings changed. Review the findings and start remediation manually.',
  remediation_already_prepared: 'This scan already has a repair. Its progress appears below.',
  remediation_findings_already_selected: 'These findings already belong to a repair. Its progress appears below.',
  remediation_task_not_enrolled: 'The product owner needs developer Task access before remediation can start.',
  remediation_defaults_not_enrolled: 'The repository needs its remediation policy configured.',
  remediation_patch_selection_ambiguous: 'Review and select the fixes manually before starting remediation.',
  remediation_scan_coverage_incomplete: 'The scan did not produce complete results. Review its status before remediation.',
  budget_exceeded: 'The Task budget does not have enough headroom.',
  remediation_automation_unavailable: 'The Task service could not complete this step. The original repair request is retained.',
};
const stages: Record<string, string> = {
  queued: 'Waiting to prepare remediation', preparing: 'Preparing fixes', preparing_task_board: 'Preparing the Task board',
  admitting_task: 'Starting the ADP Task', connecting_task: 'Connecting Task updates', task_started: 'ADP Task started — follow its progress below',
  no_fixes: 'No remediation patches were returned', existing_repair: 'Following the existing repair below',
  ineligible_scan: 'Automatic remediation does not apply to this scan',
};

export default function SecurityRemediationControls({ productId, projectId, resultId, configuration, onProgress }: {
  productId: string; projectId: string; resultId: string; configuration: Versioned<SecurityConfiguration>;
  onProgress: (value: SecurityRemediationAutomation) => void;
}) {
  const [current, setCurrent] = useState(configuration);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [progress, setProgress] = useState<SecurityRemediationAutomation | null>(null);
  const [readError, setReadError] = useState(false);
  const live = useRef(true);
  useEffect(() => { setCurrent(configuration); }, [configuration]);
  useEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const value = await getSecurityRemediationAutomation(productId, projectId, resultId);
        if (!active) return;
        setProgress(value); setReadError(false); onProgress(value);
        if (['complete', 'blocked', 'skipped'].includes(value.state)) return;
      } catch {
        if (!active) return;
        setReadError(true);
      }
      timer = setTimeout(poll, 5000);
    }
    void poll();
    return () => { active = false; clearTimeout(timer); };
  }, [productId, projectId, resultId, onProgress]);

  async function change(enabled: boolean) {
    if (saving) return;
    setSaving(true); setError('');
    try {
      const saved = await saveSecurityConfiguration(productId, projectId, { continuum_auto_remediate: enabled }, current.etag);
      if (live.current) setCurrent(saved);
    } catch {
      if (!live.current) return;
      setError('The preference could not be confirmed. Reloaded the saved setting; try again when ready.');
      try {
        const saved = await getSecurityConfiguration(productId, projectId);
        if (live.current) setCurrent(saved);
      } catch { if (live.current) setError('The saved preference could not be read. Refresh this page before changing it.'); }
    } finally { if (live.current) setSaving(false); }
  }

  return <section aria-label="Remediation controls" className="security-remediation-controls">
    <details>
    <summary>Automatic remediation for new scans: {current.value.settings.continuum_auto_remediate === true ? 'On' : 'Off'}</summary>
    <label><input type="checkbox" checked={current.value.settings.continuum_auto_remediate === true}
      disabled={saving} onChange={event => void change(event.target.checked)} /> Automatically apply remediation after new Continuum scans</label>
    <p>Saved for this product. ADP starts one Task for each new scan’s fixes, even with this page closed.
      {' '}{current.value.settings.continuum_delivery_mode === 'auto_merge' ? 'The Task reviews and merges after required CI checks pass.' : 'The Task creates a PR or MR for review.'}
      {' '}For existing findings, select the fixes below and choose Apply remediation with ADP.</p>
    </details>
    {saving && <p role="status">Saving preference…</p>}
    {error && <p role="alert">{error}</p>}
    {readError && <p role="status">Automatic remediation status is temporarily unavailable. Reconnecting…</p>}
    {progress && progress.state !== 'not_requested' && <div role="status">
      <strong>{progress.state === 'blocked' ? 'Automatic remediation needs attention' : stages[progress.stage ?? ''] ?? 'Preparing automatic remediation'}</strong>
      {progress.reason_code && <p>{reasons[progress.reason_code] ?? `Automatic remediation could not proceed (${progress.reason_code}).`}</p>}
    </div>}
  </section>;
}
