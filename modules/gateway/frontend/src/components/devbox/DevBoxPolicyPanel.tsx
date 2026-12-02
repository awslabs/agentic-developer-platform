/**
 * Dev Box Policy Panel — Issue #10301.
 *
 * `dev_box_policies.budget_usd`, `max_storage_gb` and `max_running_hours` were seed-only: the
 * platform writes a $250 / 6000 GB / 400 h default for every org (`cloud_desktop/seed.py`) and,
 * until this panel, nothing let an admin raise them. An org whose Dev Box simply ran for a few
 * weeks could hit the unraised $250 default and get a 403 ("Dev Box budget allowance exhausted")
 * with no path to fix it short of a direct database edit.
 *
 * Only the three caps an admin is actually meant to raise are editable here — instance/disk/
 * snapshot rates and the box/lease shape (max live boxes, allowed sizes, etc.) are deployment
 * pricing and topology, shown read-only for context.
 */
import { useCallback, useEffect, useState } from 'react';
import { Alert } from '@/components/ui/Alert';
import { Button } from '@/components/ui/Button';
import { Card, CardHeader } from '@/components/ui/Card';
import { Input } from '@/components/ui/Input';
import { Spinner } from '@/components/ui/Spinner';
import { getDevBoxPolicy, updateDevBoxPolicy, type DevBoxPolicy } from '@/services/devBoxPolicy';

interface DevBoxPolicyPanelProps {
  orgId: string;
  /** Permission.BUDGET_UPDATE, scoped to this org — the same gate the server enforces. */
  canManage: boolean;
}

/** Local string state for the three editable fields, so an in-progress edit never throws on a blank field. */
interface FormState {
  maxStorageGb: string;
  maxRunningHours: string;
  budgetUsd: string;
}

function toFormState(policy: DevBoxPolicy): FormState {
  return {
    maxStorageGb: policy.maxStorageGb != null ? String(policy.maxStorageGb) : '',
    maxRunningHours: policy.maxRunningHours != null ? String(policy.maxRunningHours) : '',
    budgetUsd: policy.budgetUsd != null ? String(policy.budgetUsd) : '',
  };
}

export function DevBoxPolicyPanel({ orgId, canManage }: DevBoxPolicyPanelProps) {
  const [policy, setPolicy] = useState<DevBoxPolicy | null>(null);
  const [form, setForm] = useState<FormState | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await getDevBoxPolicy(orgId);
      setPolicy(result);
      setForm(result ? toFormState(result) : null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load the Dev Box policy.');
    } finally {
      setLoading(false);
    }
  }, [orgId]);

  useEffect(() => {
    load();
  }, [load]);

  const handleSave = async () => {
    if (!form) return;
    setSaving(true);
    setError(null);
    setSaved(false);
    try {
      const maxStorageGb = form.maxStorageGb.trim() === '' ? null : Number(form.maxStorageGb);
      const maxRunningHours = form.maxRunningHours.trim() === '' ? null : Number(form.maxRunningHours);
      const budgetUsd = form.budgetUsd.trim() === '' ? null : Number(form.budgetUsd);
      if ([maxStorageGb, maxRunningHours, budgetUsd].some((value) => value !== null && (!Number.isFinite(value) || value <= 0))) {
        throw new Error('Storage, running hours and budget must each be a positive number.');
      }
      const updated = await updateDevBoxPolicy(orgId, {
        max_storage_gb: maxStorageGb,
        max_running_hours: maxRunningHours,
        budget_usd: budgetUsd,
      });
      setPolicy(updated);
      setForm(toFormState(updated));
      setSaved(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to update the Dev Box policy.');
    } finally {
      setSaving(false);
    }
  };

  if (loading) {
    return (
      <Card>
        <Spinner />
      </Card>
    );
  }

  if (!policy || !form) {
    return (
      <Card>
        <p className="text-sm text-gray-500 dark:text-gray-400">
          This organization has no Dev Box policy configured yet.
        </p>
      </Card>
    );
  }

  return (
    <Card>
      <CardHeader>
        <h3 className="text-lg font-semibold text-gray-900 dark:text-white">Dev Box policy</h3>
        <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">
          Storage, running-hours and budget caps are seeded with defaults and not raised
          automatically — an org that runs its Dev Box for a while can hit them. Raise them here
          rather than by editing the database directly.
        </p>
      </CardHeader>

      {error && <Alert variant="error" className="mb-4">{error}</Alert>}
      {saved && !error && <Alert variant="success" className="mb-4">Dev Box policy updated.</Alert>}

      <dl className="mb-4 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-sm text-gray-700 dark:text-gray-300">
        <dt>Instance hour rate</dt><dd>${policy.instanceHourRateUsd ?? '—'}/h</dd>
        <dt>Disk rate</dt><dd>${policy.diskGbHourRateUsd ?? '—'}/GB-h</dd>
        <dt>Snapshot rate</dt><dd>${policy.snapshotGbHourRateUsd ?? '—'}/GB-h</dd>
        <dt>Max live boxes</dt><dd>{policy.maxLiveBoxes}</dd>
        <dt>Max running boxes</dt><dd>{policy.maxRunningBoxes}</dd>
        <dt>Allowed sizes</dt><dd>{policy.allowedSizes.join(', ') || '—'}</dd>
      </dl>

      <div className="grid gap-4 sm:grid-cols-3">
        <Input
          label="Storage cap (GB)"
          type="number"
          min={1}
          value={form.maxStorageGb}
          disabled={!canManage || saving}
          onChange={(event) => setForm({ ...form, maxStorageGb: event.target.value })}
        />
        <Input
          label="Running-hours cap"
          type="number"
          min={1}
          value={form.maxRunningHours}
          disabled={!canManage || saving}
          onChange={(event) => setForm({ ...form, maxRunningHours: event.target.value })}
        />
        <Input
          label="Budget cap (USD)"
          type="number"
          min={1}
          value={form.budgetUsd}
          disabled={!canManage || saving}
          onChange={(event) => setForm({ ...form, budgetUsd: event.target.value })}
        />
      </div>

      {canManage ? (
        <Button className="mt-4" onClick={handleSave} disabled={saving}>
          {saving ? 'Saving…' : 'Save'}
        </Button>
      ) : (
        <p className="mt-4 text-sm text-gray-500 dark:text-gray-400">
          You do not have permission to change this organization's Dev Box policy.
        </p>
      )}
    </Card>
  );
}
