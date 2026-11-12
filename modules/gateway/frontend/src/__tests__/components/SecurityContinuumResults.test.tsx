import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import SecurityContinuumResults from '@/pages/products/services/SecurityContinuumResults';
import type { SecurityResult } from '@/services/l5Services';

const api = vi.hoisted(() => ({ prepareContinuumRemediation: vi.fn(), startContinuumRemediationTask: vi.fn(),
  verifyContinuumRemediation: vi.fn(), uploadContinuumPatchArtifacts: vi.fn() }));
vi.mock('@/services/l5Services', () => api);
const result = { result_id:'result', continuum:{ remediation_state:'proposed', fixed:false, artifacts:[
  {artifactId:'patch',artifactType:'PATCH',issue_id:'one',body:{patch:{patch:'first diff'}}},
  {artifactId:'second',artifactType:'PATCH',issue_id:'two',body:{patch:{patch:'second diff'}}},
] } } as SecurityResult;
const receipt = {state:'reviewed',fixed:false,idempotency_key:'key',patch_artifact_ids:['patch','second'],
  task_request:{inputs:{repository_binding:'repo'},acceptance_criteria:['regression passes']}};
beforeEach(() => {
  vi.resetAllMocks();
  api.verifyContinuumRemediation.mockRejectedValue(new Error('not prepared'));
  api.prepareContinuumRemediation.mockResolvedValue(receipt);
  api.uploadContinuumPatchArtifacts.mockImplementation(async (_p, _j, _r, _a, saved) => saved);
  api.startContinuumRemediationTask.mockResolvedValue({task_id:'task'});
});
it('delivers selected same-scan patches in one retained Task request', async () => {
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  const patch = within(screen.getAllByRole('article')[0]);
  fireEvent.click(patch.getByRole('checkbox', {name:'Include patch second for issue two'}));
  fireEvent.change(patch.getByLabelText('Enrolled repository alias'), {target:{value:'repo'}});
  fireEvent.change(patch.getByLabelText('Approved acceptance criteria (one per line)'), {target:{value:'regression passes'}});
  fireEvent.click(patch.getByRole('button', {name:'Review accepted — start validated delivery'}));
  await waitFor(() => expect(api.startContinuumRemediationTask).toHaveBeenCalledWith(receipt));
  expect(api.prepareContinuumRemediation).toHaveBeenCalledWith('product','project','result','patch','repo',['regression passes'],undefined,['patch','second'],undefined);
  expect(api.startContinuumRemediationTask).toHaveBeenCalledTimes(1);
});
it('restores and locks the persisted selection after reload', async () => {
  api.verifyContinuumRemediation.mockImplementation(async (_p, _j, _r, artifact) => {
    if (artifact === 'patch') return receipt;
    throw new Error('not prepared');
  });
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  const patch = within(screen.getAllByRole('article')[0]);
  await waitFor(() => expect(patch.getByRole('checkbox', {name:'Include patch second for issue two'})).toBeChecked());
  expect(patch.getByRole('checkbox')).toBeDisabled();
  expect(patch.getByLabelText('Enrolled repository alias')).toHaveValue('repo');
});
