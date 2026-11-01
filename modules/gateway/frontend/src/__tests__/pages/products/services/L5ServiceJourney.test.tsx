import { render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { CapabilitySummary, ProfileSetupSummary, ScheduleAvailability } from '@/pages/products/services/L5ServiceJourney';

describe('shared service information', () => {
  it('shows actual saved values, pinned revisions and override provenance without claiming the latest Profile', () => {
    render(<ProfileSetupSummary productId="product/a" projectId="project/a" configuration={{ revision: 4, inherited_fields: ['purpose', 'classification', 'source_refs'], settings: {
      purpose: 'Order processing', classification: 'confidential', profile_ref: { record_id: 'product/a', record_revision: '3' },
      source_refs: [{ record_id: 'architecture.md', record_revision: 'sha-one' }], region: 'us-east-1',
      overrides: [{ field: 'region', reason: 'Approved staging region', value: 'us-east-1' }],
    } }} />);
    expect(screen.getByText(/Product profile revision 3/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'View Product profile' })).toHaveAttribute('href', '/products/product%2Fa/projects/project%2Fa');
    expect(screen.getByRole('row', { name: /Purpose Order processing Product profile/ })).toBeInTheDocument();
    expect(screen.getByRole('row', { name: /Data classification confidential Product profile/ })).toBeInTheDocument();
    expect(screen.getByRole('row', { name: /Sources architecture.md · revision sha-one Product profile/ })).toBeInTheDocument();
    expect(screen.getByRole('row', { name: /Region us-east-1 Service override: Approved staging region/ })).toBeInTheDocument();
    expect(screen.getByText(/Edits to the Product profile are not automatically applied/)).toBeInTheDocument();
  });

  it('removes inherited values when access to the configuration is removed', () => {
    const view = render(<ProfileSetupSummary productId="p" projectId="j" configuration={{ settings: { purpose: 'Private purpose' } }} />);
    expect(screen.getByText('Private purpose')).toBeInTheDocument();
    view.rerender(<ProfileSetupSummary productId="p" projectId="j" configuration={null} />);
    expect(screen.queryByText('Private purpose')).not.toBeInTheDocument();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
  });

  it('keeps pen testing unavailable even when stale options or selections include it', () => {
    render(<CapabilitySummary service="security" capabilities={['threat_model', 'pentesting']} selected={['threat_model', 'pentesting']} />);
    const pentesting = within(screen.getByRole('article', { name: 'Pen testing' }));
    expect(pentesting.getByText('Not available yet')).toBeInTheDocument();
    expect(pentesting.queryByRole('button')).not.toBeInTheDocument();
    expect(pentesting.queryByRole('checkbox')).not.toBeInTheDocument();
    expect(within(screen.getByRole('article', { name: 'Code scanning' })).getByText('Not enabled for this Product')).toBeInTheDocument();
    expect(within(screen.getByRole('article', { name: 'Threat modeling' })).getByText('Selected · run readiness checked below')).toBeInTheDocument();
  });

  it.each([['devops', 'release_verification', 'Release verification'], ['devops', 'release_readiness', 'Release readiness'], ['devops', 'prevention', 'Prevention'], ['well_architected', 'resource_inspection', 'AWS resource inspection']] as const)('does not equate backend options with usable execution for %s %s', (service, capability, title) => {
    render(<CapabilitySummary service={service} capabilities={[capability]} selected={[capability]} />);
    expect(within(screen.getByRole('article', { name: title })).getByText('Not available yet')).toBeInTheDocument();
    expect(screen.queryByText('Selected · run readiness checked below')).not.toBeInTheDocument();
  });

  it('describes supported Well-Architected scheduling without implying that navigation starts work', () => {
    render(<ScheduleAvailability service="well_architected" />);
    expect(screen.getByText(/Daily UTC review schedules use the saved sources and a ready binding/)).toBeInTheDocument();
    expect(screen.getByText(/current provider readiness and owner consent/)).toBeInTheDocument();
    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });

  it('keeps Transform schedules unavailable until the backend can admit them', () => {
    render(<ScheduleAvailability service="transform" />);
    expect(screen.getByText(/Scheduled transformations: Not available yet/)).toBeInTheDocument();
    expect(screen.queryByText(/Existing backend schedules/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });

  it('does not imply that monthly FinOps templates are an installed scheduler', () => {
    render(<ScheduleAvailability service="finops" />);
    expect(screen.getByText(/Scheduled inquiries: Not available yet/)).toBeInTheDocument();
    expect(screen.queryByText(/Existing backend schedules/)).not.toBeInTheDocument();
  });
});
