import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { gitlabCommentTransport } from './gitlab-comments';
import { LiveStatusComment, createWorkerStages } from './github-comments';

test('one GitLab note carries progress and the MR outcome with no GitHub request', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'gitlab-note-'));
  const original = global.fetch;
  const oldEnvironment = { ...process.env };
  try {
    process.env.ADP_GITLAB_INSTANCE = 'https://adp.example/gitlab';
    process.env.ADP_GITLAB_PROJECT_ID = '5';
    process.env.ADP_GITLAB_TOKEN_FILE = join(directory, 'token');
    await writeFile(process.env.ADP_GITLAB_TOKEN_FILE, 'fixture-project-token');
    const send = jest.fn().mockResolvedValue({ ok: true, json: async () => ({ id: 72 }) });
    global.fetch = send;
    const live = new LiveStatusComment(createWorkerStages(), {
      owner: '', repo: '', issueNumber: 12, token: '', publicationLabel: 'Merge Request',
      transport: gitlabCommentTransport('tenant/product/repo', 12),
    });
    await live.post();
    live.setExplanation('Implementation tests passed.');
    await live.flush();
    await live.finalizeSuccess({ details: 'Completed with tests.', prUrl: 'https://adp.example/gitlab/tenant/product/repo/-/merge_requests/8' });
    expect(live.getCommentUrl()).toBe('https://adp.example/gitlab/tenant/product/repo/-/issues/12#note_72');
    const calls = send.mock.calls;
    expect(calls.filter(([, init]) => init.method === 'POST')).toHaveLength(1);
    for (const [url, init] of calls) {
      expect(url).toMatch(/^https:\/\/adp\.example\/gitlab\/api\/v4\/projects\/5\/issues\/12\/notes(?:\/72)?$/);
      expect(init.redirect).toBe('error');
      expect(init.headers['PRIVATE-TOKEN']).toBe('fixture-project-token');
    }
    expect(JSON.parse(calls.at(-1)![1].body).body).toContain('**Merge Request**:');
  } finally {
    global.fetch = original;
    process.env = oldEnvironment;
    await rm(directory, { recursive: true, force: true });
  }
});
