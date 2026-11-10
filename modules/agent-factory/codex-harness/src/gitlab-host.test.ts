import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { gitlabHost } from './gitlab-host.js';

test('planning reads the bound immutable GitLab project and paginates discussions', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'gitlab-host-'));
  try {
    const file = join(dir, 'token'); await writeFile(file, 'fixture', { mode: 0o600 });
    const context = { repository: 'tenant/product/repo', repositoryId: '5', providerInstance: 'https://adp.example/gitlab' };
    const env = { TARGET_REPO: context.repository, ADP_GITLAB_INSTANCE: context.providerInstance, ADP_GITLAB_PROJECT_ID: '5', ADP_GITLAB_TOKEN_FILE: file };
    const seen: string[] = [];
    const request = (async (url: string, options: RequestInit) => {
      seen.push(url); assert.equal(options.redirect, 'error');
      assert.equal((options.headers as Record<string, string>)['PRIVATE-TOKEN'], 'fixture');
      if (url.endsWith('/projects/5')) return Response.json({ id: 5, path_with_namespace: context.repository });
      if (url.includes('/issues/12/links')) return Response.json([{iid: 13, project_id: 6}]);
      if (url.endsWith('/issues/12')) return Response.json({ iid: 12, project_id: 5, title: 'Plan', description: 'Requirement' });
      return Response.json(url.endsWith('page=1') ? Array.from({ length: 100 }, (_, id) => ({ id, body: 'note', author: { username: 'human' } })) : [{ id: 101, body: 'amendment' }]);
    }) as typeof fetch;
    const host = gitlabHost(context, env, request), signal = new AbortController().signal;
    await host.identity(signal);
    const issue = await host.issue(12, signal);
    assert.equal(issue.comments.length, 101);
    assert.equal(issue.comments[100]?.body, 'amendment');
    await assert.rejects(host.api('/projects/tenant%2Fproduct%2Frepo/issues/12/links?per_page=100', signal), /outside/);
    const count = seen.length;
    for (const path of ['/projects/6/issues', '/projects/tenant%2Fproduct%2Frepository/issues', '/projects/tenant%2Fproduct%2Frepo/../secrets', 'https://evil.example']) {
      await assert.rejects(host.api(path, signal), /outside/);
    }
    await assert.rejects(host.api('/projects/tenant%2Fproduct%2Frepo/issues/12/notes', signal, { body: 'unreviewed write' }), /outside/);
    await assert.rejects(host.api('/projects/tenant%2Fproduct%2Frepo/issues/12/links', signal, { target_project_id: 6, target_issue_iid: 1 }), /outside/);
    assert.equal(seen.length, count);
    assert.throws(() => gitlabHost(context, { ...env, ADP_GITLAB_PROJECT_ID: '6' }, request), /protected Product/);
  } finally { await rm(dir, { recursive: true, force: true }); }
});
