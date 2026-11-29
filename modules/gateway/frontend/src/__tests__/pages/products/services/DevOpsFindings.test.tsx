import { render, screen } from '@testing-library/react';
import { expect, it } from 'vitest';
import DevOpsFindings from '@/pages/products/services/DevOpsFindings';
import type { DevOpsFinding } from '@/services/l5Services';

it('distinguishes ruled-out, confirmed and unknown native conclusions', () => {
  const findings = ['ruled_out', 'confirmed', 'new_provider_status', 'ruled_in_as_cause'].map((resolution, index): DevOpsFinding => ({
    finding_id: String(index), native_id: `hypothesis-${index}`, kind: 'operational_finding',
    claim: `Investigation ${index}`, validation: index === 0 ? 'contradicted' : index === 2 ? 'unverified' : 'supported', provider_severity: 'unknown',
    source_refs: [], evidence: [], locations: [], assumptions: [], mitigations: [],
    devops: { record_id: `record-${index}`, observed_at: '2026-11-01T00:00:00Z', resolution,
      resolution_reason: `Evidence ${index}`, supporting_observations: [], related_resources: [] },
  }));
  render(<DevOpsFindings findings={findings} />);
  expect(screen.getByText('Ruled out by AWS')).toBeVisible();
  expect(screen.getAllByText('Confirmed by AWS')).toHaveLength(2);
  expect(screen.getByText('AWS status: ruled_in_as_cause')).toBeInTheDocument();
  expect(screen.getByText('Not confirmed · AWS status: new_provider_status')).toBeVisible();
  expect(screen.getByText('Evidence 0')).toBeVisible();
});
