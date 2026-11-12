import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import SecurityContinuumResults from '@/pages/products/services/SecurityContinuumResults';
import { prepareContinuumRemediation, startContinuumRemediationTask, uploadContinuumPatchArtifacts, verifyContinuumRemediation,
  type SecurityResult, type SecurityRemediationReceipt } from '@/services/l5Services';
vi.mock('@/services/l5Services', () => ({ prepareContinuumRemediation: vi.fn(), startContinuumRemediationTask: vi.fn(),
  uploadContinuumPatchArtifacts: vi.fn(), verifyContinuumRemediation: vi.fn() }));
const result = { result_id: 'result', continuum: { artifacts: [{ artifactId: 'patch', artifactType: 'PATCH',
  body: { patch: { patch: 'reviewable diff', patchSha256: 'a'.repeat(64), delivery: { status: 'DELIVERED' } } } }] } } as SecurityResult;
const receipt: SecurityRemediationReceipt = { state: 'reviewed', fixed: false, idempotency_key: 'retained-key',
  task_request: { inputs: { repository_binding: 'product-repo' }, acceptance_criteria: ['regression passes'] } };
beforeEach(() => { vi.resetAllMocks(); vi.mocked(verifyContinuumRemediation).mockRejectedValue(new Error('not prepared')); });
describe('Continuum reviewed delivery', () => {
  it('reviews a patch, completes artifact handoff and starts the retained Task', async () => {
    vi.mocked(prepareContinuumRemediation).mockResolvedValue(receipt);
    vi.mocked(uploadContinuumPatchArtifacts).mockResolvedValue(receipt);
    vi.mocked(startContinuumRemediationTask).mockResolvedValue({ task_id: 'task' });
    render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
    expect(screen.getByText('reviewable diff')).toBeInTheDocument();
    await userEvent.type(screen.getByLabelText('Enrolled repository alias'), 'product-repo');
    await userEvent.type(screen.getByLabelText(/Approved acceptance criteria/), 'regression passes');
    vi.mocked(verifyContinuumRemediation).mockResolvedValue({ ...receipt, task_id: 'task', state: 'task_pending' });
    await userEvent.click(screen.getByRole('button', { name: /Review accepted/ }));
    await waitFor(() => expect(startContinuumRemediationTask).toHaveBeenCalledWith(receipt));
    expect(prepareContinuumRemediation).toHaveBeenCalledWith('product', 'project', 'result', 'patch', 'product-repo', ['regression passes'], undefined, ['patch'], undefined);
    expect(uploadContinuumPatchArtifacts).toHaveBeenCalledWith('product', 'project', 'result', 'patch', receipt);
    expect(await screen.findByText(/Remediation status: task_pending/)).toBeInTheDocument();
    expect(screen.queryByText(/Verified in revision/)).not.toBeInTheDocument();
  });
  it('recovers the durable Task after reload and verifies a selected rescan', async () => {
    const saved = { ...receipt, task_id: 'task', state: 'awaiting_rescan', task_observation: { state: 'completed', validated_commit: 'b'.repeat(40) } };
    vi.mocked(verifyContinuumRemediation).mockResolvedValue(saved);
    render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
    expect(await screen.findByText(/Remediation status: awaiting_rescan/)).toBeInTheDocument();
    expect(screen.getByLabelText('Enrolled repository alias')).toHaveValue('product-repo');
    expect(startContinuumRemediationTask).not.toHaveBeenCalled();
    await userEvent.type(screen.getByLabelText('Rescan result ID'), 'candidate');
    await userEvent.click(screen.getByRole('button', { name: /Refresh delivery/ }));
    await waitFor(() => expect(verifyContinuumRemediation).toHaveBeenLastCalledWith('product', 'project', 'result', 'patch', 'task', 'candidate'));
  });
  it('retains oversized patches without starting an unsupported Task', async () => {
    vi.mocked(prepareContinuumRemediation).mockResolvedValue({ ...receipt, state: 'delivery_limit_exceeded' });
    render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
    await userEvent.type(screen.getByLabelText('Enrolled repository alias'), 'product-repo');
    await userEvent.type(screen.getByLabelText(/Approved acceptance criteria/), 'regression passes');
    await userEvent.click(screen.getByRole('button', { name: /Review accepted/ }));
    expect(await screen.findByRole('alert')).toHaveTextContent('four 256 KiB Task artifacts');
    expect(startContinuumRemediationTask).not.toHaveBeenCalled();
  });
});
