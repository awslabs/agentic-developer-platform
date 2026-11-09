/** Project-scoped GitLab operations for the shared native developer. */
import { readFile } from 'node:fs/promises';

export interface GitlabProject { instance: string; projectId: number }
export function gitlabProject(): GitlabProject {
  const instance = process.env.ADP_GITLAB_INSTANCE ?? '';
  const url = new URL(instance);
  const projectId = Number(process.env.ADP_GITLAB_PROJECT_ID);
  if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash
      || !Number.isSafeInteger(projectId) || projectId < 1) throw new Error('Invalid bound GitLab project');
  return { instance: instance.replace(/\/$/, ''), projectId };
}

export async function gitlabApi<T = any>(path: string, method = 'GET', body?: unknown): Promise<T> {
  const { instance, projectId } = gitlabProject();
  // Callers can address only the admitted project. Redirects must never carry credentials.
  if (!/^\/(?:issues|merge_requests)(?:[/?]|$)/.test(path) || path.includes('..')) throw new Error('Invalid GitLab operation');
  const token = (await readFile(process.env.ADP_GITLAB_TOKEN_FILE ?? '', 'utf8')).trim();
  if (!token) throw new Error('GitLab project credential unavailable');
  const response = await fetch(`${instance}/api/v4/projects/${projectId}${path}`, {
    method, redirect: 'error', signal: AbortSignal.timeout(30_000),
    headers: { 'PRIVATE-TOKEN': token, 'Content-Type': 'application/json' },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  if (!response.ok) throw new Error(`GitLab ${method} failed (HTTP ${response.status})`);
  return await response.json() as T;
}

export async function gitlabIssue(issue: number) {
  const [value, notes] = await Promise.all([
    gitlabApi(`/issues/${issue}`), gitlabApi<any[]>(`/issues/${issue}/notes?sort=desc&per_page=100`),
  ]);
  return { number: value.iid, title: value.title, body: value.description ?? '', url: value.web_url,
    state: value.state, comments: notes.reverse().filter(n => !n.system).map(n => ({ body: n.body, author: n.author?.username })) };
}

export async function gitlabMergeRequests(branch: string): Promise<any[]> {
  return gitlabApi(`/merge_requests?state=opened&source_branch=${encodeURIComponent(branch)}`);
}

export async function publishedMergeRequest(branch: string, head: string | null, ready: boolean, base?: string) {
  for (const mr of await gitlabMergeRequests(branch)) {
    if (head !== null && mr.sha !== head || ready && (mr.draft || mr.work_in_progress) || base && mr.target_branch !== base) continue;
    const diffs = await gitlabApi<any[]>(`/merge_requests/${mr.iid}/diffs?per_page=100`);
    if (diffs.some(d => !/(?:^|\/)(?:adp-run-transcript|adp-run-report)\.md$/.test(d.new_path)
        && !d.new_path.startsWith('.adp/tasks/'))) return { url: mr.web_url as string };
  }
  return undefined;
}
