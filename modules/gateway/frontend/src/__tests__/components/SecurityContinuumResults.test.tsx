import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { readTaskEvents } from '@/services/taskActivity';
vi.mock('@/services/taskActivity', () => ({ readTaskEvents: vi.fn() }));
import SecurityContinuumResults from '@/pages/products/services/SecurityContinuumResults';
import type { SecurityResult } from '@/services/l5Services';

const api = vi.hoisted(() => ({ prepareContinuumRemediation: vi.fn(), startContinuumRemediationTask: vi.fn(),
  verifyContinuumRemediation: vi.fn(), uploadContinuumPatchArtifacts: vi.fn(), getContinuumRemediationContext: vi.fn(),
  getContinuumRemediationStatus: vi.fn(), getContinuumRemediationAttempts: vi.fn(), retryContinuumRemediation: vi.fn(), planContinuumRemediationRescan: vi.fn(), startContinuumRemediationRescan: vi.fn(), mergeContinuumRemediation: vi.fn() }));
vi.mock('@/services/l5Services', () => api);
const result = { result_id:'result', continuum:{ remediation_state:'proposed', fixed:false, artifacts:[
  {artifactId:'patch',artifactType:'PATCH',issue_id:'one',body:{patch:{patch:'first diff'}}},
  {artifactId:'second',artifactType:'PATCH',issue_id:'two',body:{patch:{patch:'second diff'}}},
] } } as SecurityResult;
const receipt = {state:'reviewed',fixed:false,idempotency_key:'key',patch_artifact_ids:['patch','second'],
  task_request:{inputs:{repository_binding:'repo'},acceptance_criteria:['regression passes']}};
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(readTaskEvents).mockImplementation(async (_task, _cursor, signal) =>
    new Promise(resolve => signal.addEventListener('abort', () => resolve())));
  api.getContinuumRemediationStatus.mockRejectedValue({status:404});
  api.getContinuumRemediationAttempts.mockResolvedValue({current_attempt_id:null,attempts:[]});
  api.getContinuumRemediationContext.mockResolvedValue({auto_rescan:true,repository_alias:'repo',repository:{repository:'example/app'},
    acceptance_criteria:['regression passes'],review_constraints:[],patch_artifact_ids:['patch','second'],validation_checks:[]});
  api.prepareContinuumRemediation.mockResolvedValue(receipt);
  api.uploadContinuumPatchArtifacts.mockImplementation(async (_p, _j, _r, _a, saved) => saved);
  api.startContinuumRemediationTask.mockResolvedValue({task_id:'task'});
  api.verifyContinuumRemediation.mockResolvedValue({...receipt,task_id:'task',state:'task_pending',auto_rescan:true});
});
it('delivers selected same-scan patches with saved repository policy in one retained Task', async () => {
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  const patch = within(screen.getAllByRole('article')[0]);
  await waitFor(() => expect(patch.getByRole('button', {name:'Apply remediation with ADP'})).toBeEnabled());
  fireEvent.click(patch.getByText('Other fixes from this scan (0 selected)'));
  fireEvent.click(patch.getByRole('checkbox', {name:'Fix 2'}));
  fireEvent.click(patch.getByRole('button', {name:'Apply remediation with ADP'}));
  await waitFor(() => expect(api.startContinuumRemediationTask).toHaveBeenCalledWith(receipt));
  expect(api.prepareContinuumRemediation).toHaveBeenCalledWith('product','project','result','patch','repo',['regression passes'],undefined,['patch','second'],[],true,'pull_request',true,undefined,undefined);
  expect(api.startContinuumRemediationTask).toHaveBeenCalledTimes(1);
  expect(screen.queryByLabelText('Enrolled repository alias')).not.toBeInTheDocument();
  expect(screen.queryByLabelText('Rescan result ID')).not.toBeInTheDocument();
});
it('restores and locks the persisted selection after reload using a status read', async () => {
  api.getContinuumRemediationStatus.mockImplementation(async (_p, _j, _r, artifact) => {
    if (artifact === 'patch') return receipt;
    throw {status:404};
  });
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  const patch = within(screen.getAllByRole('article')[0]);
  await patch.findByText('Repair settings and selected patches');
  fireEvent.click(patch.getByText('Repair settings and selected patches'));
  fireEvent.click(patch.getByText('Other fixes from this scan (1 selected)'));
  await waitFor(() => expect(patch.getByRole('checkbox', {name:'Fix 2'})).toBeChecked());
  expect(patch.getByRole('checkbox')).toBeDisabled();
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.verifyContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});
