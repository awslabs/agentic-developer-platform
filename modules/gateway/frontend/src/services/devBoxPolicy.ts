/**
 * Dev Box Policy Service
 *
 * Issue #10301: `dev_box_policies.budget_usd` (and its storage/running-hours siblings) were
 * seed-only — nothing exposed them for an admin to raise, so an org that simply used its Dev
 * Box for a few weeks hit an unraised $250 default and got a 403 with no way to fix it short of
 * a direct database edit. This mirrors the budget/ratelimit services so an admin can see and
 * raise the cap from the org dashboard.
 */

import { apiClient } from './api';

export interface DevBoxPolicy {
  orgId: string;
  deploymentId: string;
  enabled: boolean;
  maxLiveBoxes: number;
  maxRunningBoxes: number;
  allowedSizes: string[];
  maxDiskGb: number;
  maxStorageGb: number | null;
  maxRunningHours: number | null;
  instanceHourRateUsd: number | null;
  diskGbHourRateUsd: number | null;
  snapshotGbHourRateUsd: number | null;
  maxLeaseMinutes: number | null;
  idleStopMinutes: number | null;
  budgetUsd: number | null;
}

export interface DevBoxPolicyUpdateRequest {
  max_storage_gb?: number | null;
  max_running_hours?: number | null;
  budget_usd?: number | null;
}

function transformDevBoxPolicy(data: {
  org_id: string;
  deployment_id: string;
  enabled: boolean;
  max_live_boxes: number;
  max_running_boxes: number;
  allowed_sizes: string[];
  max_disk_gb: number;
  max_storage_gb: number | null;
  max_running_hours: number | null;
  instance_hour_rate_usd: number | null;
  disk_gb_hour_rate_usd: number | null;
  snapshot_gb_hour_rate_usd: number | null;
  max_lease_minutes: number | null;
  idle_stop_minutes: number | null;
  budget_usd: number | null;
}): DevBoxPolicy {
  return {
    orgId: data.org_id,
    deploymentId: data.deployment_id,
    enabled: data.enabled,
    maxLiveBoxes: data.max_live_boxes,
    maxRunningBoxes: data.max_running_boxes,
    allowedSizes: data.allowed_sizes,
    maxDiskGb: data.max_disk_gb,
    maxStorageGb: data.max_storage_gb,
    maxRunningHours: data.max_running_hours,
    instanceHourRateUsd: data.instance_hour_rate_usd,
    diskGbHourRateUsd: data.disk_gb_hour_rate_usd,
    snapshotGbHourRateUsd: data.snapshot_gb_hour_rate_usd,
    maxLeaseMinutes: data.max_lease_minutes,
    idleStopMinutes: data.idle_stop_minutes,
    budgetUsd: data.budget_usd,
  };
}

/** Get the Dev Box capacity/budget policy for an organization, or null if none exists yet. */
export async function getDevBoxPolicy(orgId: string): Promise<DevBoxPolicy | null> {
  const response = await apiClient.get<Parameters<typeof transformDevBoxPolicy>[0] | null>(
    `/admin/organizations/${orgId}/dev-box-policy`
  );
  return response ? transformDevBoxPolicy(response) : null;
}

/** Raise an organization's Dev Box caps (storage, running hours, budget). */
export async function updateDevBoxPolicy(orgId: string, data: DevBoxPolicyUpdateRequest): Promise<DevBoxPolicy> {
  const response = await apiClient.put<Parameters<typeof transformDevBoxPolicy>[0]>(
    `/admin/organizations/${orgId}/dev-box-policy`,
    data
  );
  return transformDevBoxPolicy(response);
}
