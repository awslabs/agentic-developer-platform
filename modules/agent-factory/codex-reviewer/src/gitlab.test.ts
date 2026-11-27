import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { developerPrompt, validateTask } from './developer.js';
import { createGitlabStory, gitlabIssue, publishedMergeRequest, gitlabApi } from './gitlab.js';

test('GitLab developer keeps nested product paths and native MR instructions', () => {
  const task = { provider: 'gitlab' as const, repository: 'tenant/product/repo', issue: 5, workspace: '/tmp/work', model: 'openai.gpt-6-sol' };
  validateTask(task);
  assert.throws(() => validateTask({ ...task, repository: 'tenant/../repo' }));
  assert.throws(() => validateTask({ ...task, provider: 'github' }));
  const prompt = developerPrompt(task, { body: 'Implement and test' }, 'agent/issue-5', '');
  assert.match(prompt, /adp-gitlab mr create/);
  assert.doesNotMatch(prompt, /gh pr create/);
});

test('GitLab architect keeps its design role and native story publication', () => {
  const task = { provider: 'gitlab' as const, persona: 'architect' as const, repository: 'tenant/product/repo', issue: 5, workspace: '/tmp/work', model: 'fixture' };
  validateTask(task);
  const prompt = developerPrompt(task, { body: 'Design and create linked stories' }, 'agent/issue-5', '');
  assert.match(prompt, /adp-gitlab issue create --parent 5/);
  assert.match(prompt, /adp-gitlab mr create/);
  assert.match(prompt, /Do not implement the proposed system/);
  assert.doesNotMatch(prompt, /Use gh pr create/);
});

test('developer and architect append advisory context below the unchanged task prompt', () => {
  for (const persona of ['developer', 'architect'] as const) {
    const task = { provider: 'gitlab' as const, persona, repository: 'tenant/product/repo', issue: 5, workspace: '/tmp/work', model: 'fixture' };
    const baseline = developerPrompt(task, { body: 'Implement and test' }, 'agent/issue-5', '');
    const advisory = '\n\nAdvisory planning data: workspace-a; execution must revalidate.';
    assert.equal(developerPrompt({ ...task, repositoryContext: advisory }, { body: 'Implement and test' }, 'agent/issue-5', ''), baseline + advisory);
    assert.equal(developerPrompt({ ...task, repositoryContext: '' }, { body: 'Implement and test' }, 'agent/issue-5', ''), baseline);
  }
});

test('GitLab story publication reconciles an existing story and link after a lost response', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'gitlab-story-'));
  const previous = { ...process.env }, originalFetch = globalThis.fetch;
  t.after(async () => { process.env = previous; globalThis.fetch = originalFetch; await rm(directory, { recursive: true, force: true }); });
  process.env.ADP_GITLAB_INSTANCE = 'https://adp.example/gitlab';
  process.env.ADP_GITLAB_PROJECT_ID = '5'; process.env.ISSUE_NUMBER = '12';
  process.env.ADP_GITLAB_TOKEN_FILE = join(directory, 'token');
  await writeFile(process.env.ADP_GITLAB_TOKEN_FILE, 'fixture');
  let story: any, linked = false, creates = 0, links = 0;
  globalThis.fetch = async (url, init) => {
    const path = new URL(String(url)).pathname;
    if (init?.method === 'POST') {
      const body = JSON.parse(String(init.body));
      if (path.endsWith('/links')) {
        assert.equal(body.target_project_id, 5); assert.equal(body.target_issue_iid, 13);
        linked = true; links++;
        throw new Error('Lost link response');
      }
      creates++; story = { iid: 13, project_id: 5, title: body.title, description: body.description };
      return Response.json(story);
    }
    return Response.json(path.endsWith('/links') ? (linked ? [story] : []) : (story ? [story] : []));
  };
  await assert.rejects(createGitlabStory(12, 'storage', 'Storage', 'Implement storage'), /Lost link response/);
  assert.equal((await createGitlabStory(12, 'storage', 'Storage', 'Implement storage')).iid, 13);
  assert.equal(creates, 1); assert.equal(links, 1);
  await assert.rejects(createGitlabStory(99, 'storage', 'Storage', 'Implement storage'), /binding/);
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
