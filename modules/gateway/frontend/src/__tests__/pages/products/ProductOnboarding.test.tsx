import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import ProductOnboarding from '@/pages/products/ProductOnboarding';
import { getOnboarding, getProduct, listProductChanges, saveFinancialsStep, setFinancialsApplicabilityStep, startOnboarding, type OnboardingSession } from '@/services/products';

vi.mock('@/services/products', () => ({
  getOnboarding: vi.fn(), getProduct: vi.fn(), listProductChanges: vi.fn(), saveFinancialsStep: vi.fn(), setFinancialsApplicabilityStep: vi.fn(), startOnboarding: vi.fn(), productReceipt: () => 'browser_receipt_12345',
}));

const saved: OnboardingSession = {
  id: 'saved-session', product_id: 'product-1', project_id: 'project-1', revision: 1, state: 'open',
  steps: {
    information: { status: 'complete' }, basic: { status: 'not_started' },
    advanced: { status: 'not_started' }, financials: { status: 'not_started' },
  },
  progress: { completed: 2, applicable: 2, percentage: 100, maturity: 'saved' },
};
const props = { productId: 'product-1', projectId: 'project-1', revision: 1, userId: 'actor-1', orgId: 'org-1' };

beforeEach(() => {
  sessionStorage.clear();
  vi.resetAllMocks();
  vi.mocked(startOnboarding).mockResolvedValue(saved);
  vi.mocked(getOnboarding).mockResolvedValue(saved);
  vi.mocked(getProduct).mockResolvedValue({ tenant_id: 'org-1', product_id: 'product-1', project_id: 'project-1', revision: 1,
    product: { name: 'Sample', purpose: 'Plan', intended_users: ['Person'], owner_ref: { kind: 'user', id: 'actor-1' } },
    project: { id: 'project-1', name: 'Sample', owner_user_id: 'actor-1' }, configuration: {} });
  vi.mocked(listProductChanges).mockResolvedValue({ items: [{ event_id: 'change-1', revision: 1 }] });
  vi.mocked(saveFinancialsStep).mockResolvedValue({ ...saved, revision: 2 });
  vi.mocked(setFinancialsApplicabilityStep).mockResolvedValue({ ...saved, revision: 2 });
});

describe('Product onboarding', () => {
  it('starts via the shared API, independently reads the server result, and resumes after remount', async () => {
    const view = render(<ProductOnboarding {...props} />);
    fireEvent.click(screen.getByRole('button', { name: 'Start or resume onboarding' }));
    await waitFor(() => expect(getOnboarding).toHaveBeenCalledWith('product-1', 'project-1', 'saved-session'));
    expect(startOnboarding).toHaveBeenCalledWith('product-1', 'project-1', 1, 'browser_receipt_12345');
    expect(await screen.findByText(/2\/2 checks · 100% · Saved/)).toBeInTheDocument();
    expect(screen.getByText('financials: not_started')).toBeInTheDocument();
    view.unmount();
    vi.clearAllMocks();
    render(<ProductOnboarding {...props} />);
    expect(await screen.findByText(/Session saved-session · Revision 1/)).toBeInTheDocument();
    expect(startOnboarding).not.toHaveBeenCalled();
    expect(getOnboarding).toHaveBeenCalledWith('product-1', 'project-1', 'saved-session');
  });

  it('keeps an uncertain receipt on retry and does not leak the old Project across a scope switch', async () => {
    vi.mocked(startOnboarding).mockRejectedValueOnce(new Error('offline')).mockResolvedValue(saved);
    const view = render(<ProductOnboarding {...props} />);
    fireEvent.click(screen.getByRole('button', { name: 'Start or resume onboarding' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/same request/);
    fireEvent.click(screen.getByRole('button', { name: 'Start or resume onboarding' }));
    await screen.findByText(/Session saved-session/);
    expect(vi.mocked(startOnboarding).mock.calls[0][3]).toBe(vi.mocked(startOnboarding).mock.calls[1][3]);
    view.rerender(<ProductOnboarding {...props} projectId="project-2" />);
    await waitFor(() => expect(screen.queryByText(/Session saved-session/)).not.toBeInTheDocument());
  });
});

it('edits a proposed allocation and displays confirmed Financials without converting its decimal', async () => {
  render(<ProductOnboarding {...props} />);
  fireEvent.click(screen.getByRole('button', { name: 'Start or resume onboarding' }));
  await screen.findByRole('form', { name: 'Financials' });
  fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Compute plan' } });
  fireEvent.change(screen.getByLabelText('Amount'), { target: { value: '75.00' } });
  fireEvent.change(screen.getByLabelText('Period start'), { target: { value: '2026-10-01' } });
  fireEvent.change(screen.getByLabelText('Period end'), { target: { value: '2026-12-31' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save proposed allocation' }));
  await waitFor(() => expect(saveFinancialsStep).toHaveBeenCalled());
  const allocation = vi.mocked(saveFinancialsStep).mock.calls[0][4].allocations?.[0];
  expect(allocation).toMatchObject({ amount: { amount: '75.00', currency: 'USD' },
    approval_status: 'proposed', owner_ref: { kind: 'user', id: 'actor-1' },
    target_ref: { tenant_id: 'org-1', project_id: 'project-1', record_id: 'product-1', record_revision: 'change-1' } });
});

it('offers only fresh connector-backed Initiative references and an optional release target date', async () => {
  const reference = { tenant_id: 'org-1', project_id: 'project-1', source_connection_id: 'external.catalog',
    record_type: 'initiative', record_id: 'existing-initiative', record_revision: 'version-1' };
  vi.mocked(getProduct).mockResolvedValue({ tenant_id: 'org-1', product_id: 'product-1', project_id: 'project-1', revision: 1,
    product: { name: 'Sample', purpose: 'Plan', intended_users: ['Person'], owner_ref: { kind: 'user', id: 'actor-1' } },
    project: { id: 'project-1', name: 'Sample', owner_user_id: 'actor-1' }, configuration: {},
    provenance: [{ state: 'accepted', method: 'connector', paths: ['/configuration/financials/initiatives'],
      source_refs: [reference], observed_at: '2026-10-19T00:00:00Z', stale_after: '2099-01-01T00:00:00Z' }] });
  render(<ProductOnboarding {...props} />);
  fireEvent.click(screen.getByRole('button', { name: 'Start or resume onboarding' }));
  await screen.findByRole('form', { name: 'Financials' });
  fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Future plan' } });
  fireEvent.change(screen.getByLabelText('Amount'), { target: { value: '75.00' } });
  fireEvent.change(screen.getByLabelText('Period start'), { target: { value: '2026-10-01' } });
  fireEvent.change(screen.getByLabelText('Period end'), { target: { value: '2026-12-31' } });
  fireEvent.change(screen.getByLabelText('Existing Initiative'), { target: { value: JSON.stringify(reference) } });
  fireEvent.change(screen.getByLabelText('Release target date'), { target: { value: '2026-12-01' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save proposed allocation' }));
  await waitFor(() => expect(saveFinancialsStep).toHaveBeenCalled());
  expect(vi.mocked(saveFinancialsStep).mock.calls[0][4]).toMatchObject({ initiatives: [reference], release_target_date: '2026-12-01' });
});

it('does not carry an unsaved allocation into another Project', async () => {
  vi.mocked(listProductChanges).mockResolvedValueOnce({ items: [{ event_id: 'creation-1', revision: 1 }] })
    .mockResolvedValueOnce({ items: [{ event_id: 'binding-2', revision: 2 }] });
  const view = render(<ProductOnboarding {...props} />);
  fireEvent.click(screen.getByRole('button', { name: 'Start or resume onboarding' }));
  await screen.findByRole('form', { name: 'Financials' });
  fireEvent.change(screen.getByLabelText('Amount'), { target: { value: '75.00' } });
  expect(screen.getByLabelText('Amount')).toHaveValue('75.00');
  view.rerender(<ProductOnboarding {...props} projectId="project-2" />);
  await waitFor(() => expect(screen.queryByRole('form', { name: 'Financials' })).not.toBeInTheDocument());
  fireEvent.click(screen.getByRole('button', { name: 'Start or resume onboarding' }));
  await screen.findByRole('form', { name: 'Financials' });
  expect(getProduct).toHaveBeenLastCalledWith('product-1', 'project-2');
  expect(screen.getByLabelText('Amount')).toHaveValue('');
  fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Second plan' } });
  fireEvent.change(screen.getByLabelText('Amount'), { target: { value: '120.00' } });
  fireEvent.change(screen.getByLabelText('Period start'), { target: { value: '2026-10-01' } });
  fireEvent.change(screen.getByLabelText('Period end'), { target: { value: '2026-12-31' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save proposed allocation' }));
  await waitFor(() => expect(saveFinancialsStep).toHaveBeenCalled());
  expect(vi.mocked(saveFinancialsStep).mock.calls[0][4].allocations?.[0]).toMatchObject({
    amount: { amount: '120.00', currency: 'USD' },
    target_ref: { project_id: 'project-2', record_revision: 'binding-2' },
  });
});

it('chooses Later and Not Applicable without clearing a saved manual amount', async () => {
  const reference = { tenant_id: 'org-1', project_id: 'project-1', source_connection_id: 'adp.profile',
    record_type: 'product', record_id: 'product-1', record_revision: 'change-1' };
  vi.mocked(getProduct).mockResolvedValue({ tenant_id: 'org-1', product_id: 'product-1', project_id: 'project-1', revision: 1,
    product: { name: 'Sample', purpose: 'Plan', intended_users: ['Person'], owner_ref: { kind: 'user', id: 'actor-1' } },
    project: { id: 'project-1', name: 'Sample', owner_user_id: 'actor-1' }, configuration: {
      financials: { allocations: [{ id: 'allocation-1', name: 'Current plan', target_ref: reference,
        amount: { amount: '75.00', currency: 'USD' }, category: 'ai', period_start: '2026-10-01',
        period_end: '2026-12-31', approval_status: 'proposed', owner_ref: { kind: 'user', id: 'actor-1' } }] },
    } });
  render(<ProductOnboarding {...props} />);
  fireEvent.click(screen.getByRole('button', { name: 'Start or resume onboarding' }));
  await screen.findByRole('form', { name: 'Financials' });
  expect(screen.getByLabelText('Amount')).toHaveValue('75.00');
  fireEvent.click(screen.getByRole('button', { name: 'Financials Later' }));
  await waitFor(() => expect(setFinancialsApplicabilityStep).toHaveBeenCalledWith(
    'product-1', 'project-1', 'saved-session', 1, 'later', 'Deferred for later.'));
  expect(screen.getByLabelText('Amount')).toHaveValue('75.00');
  await waitFor(() => expect(screen.getByRole('button', { name: 'Financials Later' })).not.toBeDisabled());
  fireEvent.change(screen.getByLabelText('Applicability reason'), { target: { value: 'Planning not needed' } });
  fireEvent.click(screen.getByRole('button', { name: 'Financials Not Applicable' }));
  await waitFor(() => expect(setFinancialsApplicabilityStep).toHaveBeenCalledWith(
    'product-1', 'project-1', 'saved-session', 2, 'not_applicable', 'Planning not needed'));
  expect(screen.getByLabelText('Amount')).toHaveValue('75.00');
});
