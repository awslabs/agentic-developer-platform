import { readFile } from 'node:fs/promises';
import type { CommentTransport } from './github-comments';

/** Only this run's admitted project and issue, never a URL from issue content. */
export function gitlabCommentTransport(repository: string, issue: number): CommentTransport {
  const instance = (process.env.ADP_GITLAB_INSTANCE ?? '').replace(/\/$/, '');
  const parsed = new URL(instance);
  const project = Number(process.env.ADP_GITLAB_PROJECT_ID);
  if (parsed.protocol !== 'https:' || parsed.username || parsed.password || parsed.search || parsed.hash
      || !Number.isSafeInteger(project) || project < 1 || !Number.isSafeInteger(issue) || issue < 1
      || !/^[\w.-]+(?:\/[\w.-]+)+$/.test(repository) || repository.split('/').some(p => p === '.' || p === '..')) {
    throw new Error('Invalid GitLab comment binding');
  }
  const resource = process.env.ADP_GITLAB_TARGET_KIND === "merge_request" ? "merge_requests" : "issues";
  const send = async (method: string, suffix: string, body: string) => {
    const token = (await readFile(process.env.ADP_GITLAB_TOKEN_FILE ?? '', 'utf8')).trim();
    if (!token) throw new Error('GitLab project credential unavailable');
    const response = await fetch(`${instance}/api/v4/projects/${project}/${resource}/${issue}/notes${suffix}`, {
      method, redirect: 'error', signal: AbortSignal.timeout(30_000),
      headers: { 'PRIVATE-TOKEN': token, 'Content-Type': 'application/json' }, body: JSON.stringify({ body }),
    });
    if (!response.ok) throw new Error(`GitLab progress update failed (HTTP ${response.status})`);
    return await response.json() as { id: number };
  };
  return {
    async post(body) { return (await send('POST', '', body)).id; },
    async update(id, body) { await send('PUT', `/${id}`, body); },
    url(id) { return `${instance}/${repository}/-/${resource}/${issue}#note_${id}`; },
  };
}
