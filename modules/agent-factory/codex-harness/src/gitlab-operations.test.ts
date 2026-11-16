import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { gitlabOperations } from './gitlab-operations.js';

test('registered GitLab repair preserves native merge gates and verifies actual target jobs', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'gitlab-ops-'));
  const env = { ...process.env }; t.after(async () => { process.env = env; await rm(dir, { recursive: true, force: true }); });
  process.env.ADP_GITLAB_TOKEN_FILE = join(dir, 'token'); await writeFile(process.env.ADP_GITLAB_TOKEN_FILE, 'private-fixture');
  const context = { repository: 'tenant/product/repo', repositoryId: '5', providerInstance: 'https://adp.test/gitlab', issue: 12,
    operations: { issue: 12, ref: 'ci-fixture', base_sha: 'a'.repeat(40), paths: ['docs/check.txt'], retry_job_ids: [7],
      acceptance_jobs: ['unit'], allow_merge: true, expires_at: new Date(Date.now()+60000).toISOString() } };
  let branch: any = null, target = 'a'.repeat(40), status = 'failed', mr: any = null, mutations = 0;
  const commit = 'b'.repeat(40), merged = 'c'.repeat(40), branchName = 'agent/codex-issue-12-run';
  const pipeline = (id: number) => ({ id, project_id: 5, sha: id === 1 ? target : commit, ref: id === 1 ? 'ci-fixture' : branchName, status, web_url: 'https://adp.test/pipeline' });
  const request: typeof fetch = async (url, init) => {
    assert.equal(init?.redirect, 'error');
    const value = new URL(String(url)), path = value.pathname.split('/projects/5')[1]!;
    assert.ok(value.pathname.startsWith('/gitlab/api/v4/projects/5/'));
    if (init?.method === 'GET') {
      if (path === '/repository/branches/ci-fixture') return Response.json({ name: 'ci-fixture', commit: { id: target } });
      if (path.startsWith('/repository/branches/')) return branch ? Response.json(branch) : new Response('', { status: 404 });
      if (path.startsWith('/repository/files/')) return Response.json({ file_path: 'docs/check.txt', encoding: 'base64', size: 7,
        content: Buffer.from('broken\n').toString('base64'), last_commit_id: context.operations.base_sha });
      if (path === '/pipelines') return Response.json([pipeline(value.searchParams.get('ref') === 'ci-fixture' ? 1 : 2)]);
      if (path.endsWith('/jobs')) return Response.json([{ id: 8, name: 'unit', status, web_url: 'https://adp.test/job' }]);
      if (path.startsWith('/pipelines/')) return Response.json(pipeline(Number(path.split('/')[2])));
      if (path === '/merge_requests') return Response.json(mr ? [mr] : []);
      if (path === '/merge_requests/3') return Response.json(mr);
    }
    mutations++;
    const body = JSON.parse(String(init?.body));
    if (path === '/repository/commits') {
      assert.equal(body.start_sha, context.operations.base_sha);
      assert.deepEqual(body.actions, [{ file_path: 'docs/check.txt', action: 'update', content: 'fixed\n', last_commit_id: context.operations.base_sha }]);
      branch = { name: branchName, commit: { id: commit } }; return Response.json({ id: commit, parent_ids: [context.operations.base_sha] });
    }
    if (path === '/merge_requests') {
      assert.equal(body.target_branch, 'ci-fixture');
      mr = { iid: 3, source_project_id: 5, target_project_id: 5, source_branch: branchName, target_branch: 'ci-fixture', sha: commit, state: 'opened', detailed_merge_status: 'mergeable' };
      return Response.json(mr);
    }
    if (path === '/merge_requests/3/merge') {
      assert.deepEqual(body, { sha: commit, auto_merge: false }); target = merged;
      return Response.json({ ...mr, state: 'merged', merge_commit_sha: merged });
    }
    throw new Error('Unexpected request');
  };
  const tools = gitlabOperations(context, 'run', async (_n,_a,work) => work(), () => {}, request);
  const signal = AbortSignal.timeout(10000);
  await assert.rejects(tools.execute('gitlab_ops_write', { path: '.gitlab-ci.yml', expected_sha256: null, content: 'bad' }, signal), /outside/);
  const read = JSON.parse((await tools.execute('gitlab_ops_read', { path: 'docs/check.txt' }, signal)).content);
  await assert.rejects(tools.execute('gitlab_ops_write', { path: 'docs/check.txt', expected_sha256: '0'.repeat(64), content: 'fixed\n' }, signal), /changed/);
  await tools.execute('gitlab_ops_write', { path: 'docs/check.txt', expected_sha256: read.sha256, content: 'fixed\n' }, signal);
  await tools.execute('gitlab_ops_publish', { title: 'Repair fixture', body: 'Fix task' }, signal);
  assert.equal(mutations, 2);
  assert.equal(JSON.parse((await tools.execute('gitlab_ops_merge', {}, signal)).content).blocked, true);
  await assert.rejects(tools.verify(signal), /not reached/);
  status = 'success'; await tools.execute('gitlab_ops_merge', {}, signal);
  status = 'running'; await assert.rejects(tools.verify(signal), /pending/);
  status = 'success'; const receipt = await tools.verify(signal);
  assert.equal(receipt.source_sha, merged); assert.equal(receipt.pipeline_id, 1); assert.equal(receipt.jobs[0]!.name, 'unit');
  target = 'd'.repeat(40); await assert.rejects(tools.verify(signal), /moved/);
  assert.equal(mutations, 3);
});

test('operations rejects unregistered or environment-job retries and masks bound credentials in logs', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'gitlab-ops-retry-'));
  const previous = process.env.ADP_GITLAB_TOKEN_FILE;
  t.after(async () => { if (previous === undefined) delete process.env.ADP_GITLAB_TOKEN_FILE; else process.env.ADP_GITLAB_TOKEN_FILE = previous; await rm(dir, { recursive: true, force: true }); });
  process.env.ADP_GITLAB_TOKEN_FILE = join(dir, 'token'); await writeFile(process.env.ADP_GITLAB_TOKEN_FILE, 'private-fixture');
  const context = { repository: 'tenant/product/repo', repositoryId: '5', providerInstance: 'https://adp.test/gitlab', issue: 12,
    operations: { issue: 12, ref: 'fixture', base_sha: 'a'.repeat(40), paths: ['docs/check.txt'], retry_job_ids: [7],
      acceptance_jobs: ['unit'], allow_merge: false, expires_at: new Date(Date.now()+60000).toISOString() } };
  let environment = false, mutations = 0;
  const request: typeof fetch = async (url, init) => {
    const path = new URL(String(url)).pathname;
    if (init?.method === 'POST') { mutations++; return Response.json({ id: 8, pipeline: { id: 1 }, status: 'pending' }); }
    if (path.endsWith('/trace')) return new Response('PRIVATE-TOKEN=private-fixture password=hidden glpat-fake');
    if (path.includes('/jobs/')) return Response.json({ id: Number(path.split('/').at(-1)), status: 'failed', pipeline: { id: 1, sha: 'a'.repeat(40) }, ...(environment ? { environment: { name: 'prod' } } : {}) });
    return Response.json({ id: 1, project_id: 5, ref: 'fixture', sha: 'a'.repeat(40), status: 'failed' });
  };
  const tools = gitlabOperations(context, 'run', async (_n,_a,work) => work(), () => {}, request), signal = AbortSignal.timeout(10000);
  await assert.rejects(tools.execute('gitlab_ops_retry', { job_id: 9 }, signal), /outside/);
  environment = true; await assert.rejects(tools.execute('gitlab_ops_retry', { job_id: 7 }, signal), /outside/);
  environment = false;
  const log = (await tools.execute('gitlab_ops_log', { job_id: 7 }, signal)).content;
  assert.ok(!log.includes('private-fixture') && !log.includes('hidden') && !log.includes('glpat-fake'));
  await tools.execute('gitlab_ops_retry', { job_id: 7 }, signal);
  await assert.rejects(tools.execute('gitlab_ops_retry', { job_id: 7 }, signal), /outside/);
  assert.equal(mutations, 1);
});
