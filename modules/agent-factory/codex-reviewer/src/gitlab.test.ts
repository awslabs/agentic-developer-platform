import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { developerPrompt, validateTask } from './developer.js';
import { gitlabIssue, publishedMergeRequest, gitlabApi } from './gitlab.js';

test('GitLab developer keeps nested product paths and native MR instructions', () => {
  const task = { provider: 'gitlab' as const, repository: 'tenant/product/repo', issue: 5, workspace: '/tmp/work', model: 'openai.gpt-6-sol' };
  validateTask(task);
  assert.throws(() => validateTask({ ...task, repository: 'tenant/../repo' }));
  assert.throws(() => validateTask({ ...task, provider: 'github' }));
  const prompt = developerPrompt(task, { body: 'Implement and test' }, 'agent/issue-5', '');
  assert.match(prompt, /adp-gitlab mr create/);
  assert.doesNotMatch(prompt, /gh pr create/);
});

test('GitLab issue and MR verification use only the bound project and reject incomplete publication', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'gitlab-test-'));
  const previous = { ...process.env };
  const originalFetch = globalThis.fetch;
  t.after(async () => { process.env = previous; globalThis.fetch = originalFetch; await rm(directory, { recursive: true, force: true }); });
  process.env.ADP_GITLAB_INSTANCE = 'https://adp.example/gitlab';
  process.env.ADP_GITLAB_PROJECT_ID = '5';
  process.env.ADP_GITLAB_TOKEN_FILE = join(directory, 'token');
  await writeFile(process.env.ADP_GITLAB_TOKEN_FILE, 'test-project-credential');
  let draft = true, sha = 'head', file = 'src/parser.ts', target = 'main';
  globalThis.fetch = async (url, init) => {
    assert.match(String(url), /^https:\/\/adp\.example\/gitlab\/api\/v4\/projects\/5\//);
    assert.equal(init?.redirect, 'error');
    assert.equal((init?.headers as Record<string, string>)['PRIVATE-TOKEN'], 'test-project-credential');
    const path = new URL(String(url)).pathname;
    const result = path.endsWith('/notes') ? [{ body: 'Also add tests', author: { username: 'user' } }]
      : path.endsWith('/issues/12') ? { iid: 12, description: 'Task', title: 'Fix parser' }
      : path.endsWith('/diffs') ? [{ new_path: file }]
      : [{ iid: 4, draft, sha, target_branch: target, web_url: 'https://adp.example/gitlab/tenant/product/repo/-/merge_requests/4' }];
    return new Response(JSON.stringify(result), { status: 200 });
  };
  assert.equal((await gitlabIssue(12)).comments[0]!.body, 'Also add tests');
  assert.equal(await publishedMergeRequest('agent/issue-12', 'head', true, 'main'), undefined);
  draft = false; sha = 'old';
  assert.equal(await publishedMergeRequest('agent/issue-12', 'head', true, 'main'), undefined);
  sha = 'head'; file = '.adp/tasks/12.json';
  assert.equal(await publishedMergeRequest('agent/issue-12', 'head', true, 'main'), undefined);
  file = 'src/parser.ts'; target = 'wrong-base';
  assert.equal(await publishedMergeRequest('agent/issue-12', 'head', true, 'main'), undefined);
  target = 'main';
  assert.match((await publishedMergeRequest('agent/issue-12', 'head', true, 'main'))!.url, /merge_requests\/4$/);
  await assert.rejects(gitlabApi('/users/1'), /Invalid GitLab operation/);
});
