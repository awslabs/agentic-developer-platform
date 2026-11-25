import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { GitlabReviewClient } from './gitlab-review.js';
import { parseEnvelope } from './contracts.js';

test('GitLab review envelope retains nested Product repository and gateway-bound MR revision', () => {
  const envelope = { version: '1.0', persona: 'agent-codex-reviewer', channel: 'gitlab', message_id: 'run', arrived_at: 'now', tenant_id: 'tenant',
    source_ref: { repo: 'tenant/product/repo', issue: 9, pr: 9, installation_id: 0 },
    payload: { provider: 'gitlab', content: { body: 'Review it' } },
    gitlab_review: { number: 9, head_ref: 'agent/codex-issue-3-abcd', base_ref: 'main', expected_head_sha: 'a'.repeat(40), html_url: 'https://adp.example/gitlab/tenant/product/repo/-/merge_requests/9' } };
  const parsed = parseEnvelope(JSON.stringify(envelope));
  assert.equal(parsed.kind, 'codex_pr_review');
  if (parsed.kind !== 'codex_pr_review') throw new Error('Wrong review kind');
  assert.equal(parsed.pull_request.issue_number, 3);
  assert.equal(parsed.pull_request.number, 9);
  assert.equal(parsed.pull_request.expected_head_sha, 'a'.repeat(40));
  assert.throws(() => parseEnvelope(JSON.stringify({ ...envelope, source_ref: { ...envelope.source_ref, pr: 10 } })), /binding/);
});

test('assigned GitLab reviewer uses the authenticated merge boundary without a project-token write', async t => {
  const env = { ...process.env }, request = globalThis.fetch;
  t.after(() => { process.env = env; globalThis.fetch = request; });
  process.env.TARGET_REPO = 'tenant/product/repo';
  globalThis.fetch = async () => { throw new Error('Assigned merge must not use the project token'); };
  let calls = 0;
  const client = new GitlabReviewClient('tenant/product/repo', 9, async (sha, method, base) => {
    calls++; assert.equal(base, 'b'.repeat(40)); assert.equal(sha, 'a'.repeat(40)); assert.equal(method, 'squash'); return 'c'.repeat(40);
  });
  assert.equal(await client.mergeReviewed(9, 'a'.repeat(40), 'squash', 'b'.repeat(40)), 'c'.repeat(40));
  await assert.rejects(client.mergeReviewed(10, 'a'.repeat(40), 'squash', 'b'.repeat(40)), /mismatch/);
  await assert.rejects(client.mergeReviewed(9, 'bad', 'squash', 'b'.repeat(40)), /mismatch/);
  await assert.rejects(client.mergeReviewed(9, 'a'.repeat(40), 'rebase', 'b'.repeat(40)), /unavailable/);
  assert.equal(calls, 1);
});

test('GitLab review requires same-project head, reads actual jobs and preserves native merge requirements', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'gitlab-review-'));
  const env = { ...process.env }, request = globalThis.fetch;
  t.after(async () => { process.env = env; globalThis.fetch = request; await rm(dir, { recursive: true, force: true }); });
  Object.assign(process.env, { TARGET_REPO: 'tenant/product/repo', ADP_GITLAB_INSTANCE: 'https://adp.example/gitlab', ADP_GITLAB_PROJECT_ID: '5', ADP_GITLAB_TOKEN_FILE: join(dir, 'token') });
  await writeFile(join(dir, 'token'), 'fixture');
  let mergeable = 'not_approved', head = 'a'.repeat(40), job = 'failed', mutations = 0, sourceProject = 5;
  let pipelineHead: string | undefined;
  globalThis.fetch = async (url, init) => {
    assert.equal(init?.redirect, 'error');
    const path = new URL(String(url)).pathname;
    assert.ok(path.startsWith('/gitlab/api/v4/projects/5/'));
    const mr = { iid: 9, project_id: 5, source_project_id: sourceProject, target_project_id: 5, source_branch: 'agent/codex-issue-3-abcd', target_branch: 'main', sha: head, state: 'opened', detailed_merge_status: mergeable };
    if (init?.method === 'PUT') {
      mutations++; assert.deepEqual(JSON.parse(String(init.body)), { sha: head, auto_merge: false });
      return Response.json({ ...mr, state: 'merged', merge_commit_sha: 'c'.repeat(40) });
    }
    if (path.includes('/repository/branches/')) return Response.json({ name: 'main', commit: { id: 'b'.repeat(40) } });
    if (path.endsWith('/pipelines')) return Response.json(pipelineHead === '' ? [] : [{ id: 7, sha: pipelineHead ?? head, status: job, web_url: 'https://adp.example/pipeline' }]);
    if (path.endsWith('/jobs')) return Response.json([{ name: 'unit', status: job, allow_failure: false }]);
    return Response.json(mr);
  };
  const client = new GitlabReviewClient('tenant/product/repo', 9);
  assert.deepEqual((await client.checks(head)).failing, ['unit', 'GitLab pipeline']);
  await assert.rejects(client.merge(9, head), /requirements/); assert.equal(mutations, 0);
  mergeable = 'mergeable';
  await assert.rejects(client.merge(9, 'b'.repeat(40)), /requirements/); assert.equal(mutations, 0);
  job = 'success'; assert.equal((await client.checks(head)).ready, true);
  pipelineHead = 'd'.repeat(40);
  const awaitingCurrent = await client.checks(head);
  assert.equal(awaitingCurrent.ready, false);
  assert.equal(awaitingCurrent.total, 1);
  assert.deepEqual(awaitingCurrent.pending, ['GitLab pipeline for current head']);
  pipelineHead = ''; assert.equal((await client.checks(head)).total, 0);
  pipelineHead = undefined;
  assert.equal(await client.merge(9, head), 'c'.repeat(40)); assert.equal(mutations, 1);
  sourceProject = 6; await assert.rejects(client.getPullRequest(9), /target changed/);
});
