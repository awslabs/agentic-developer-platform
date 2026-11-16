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
  if (!/^\/(?:issues|merge_requests|repository\/branches|pipelines)(?:[/?]|$)/.test(path) || path.includes('..')) throw new Error('Invalid GitLab operation');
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

export async function createGitlabStory(parent: number, key: string, title: string, description: string) {
  if (parent !== Number(process.env.ISSUE_NUMBER) || !Number.isSafeInteger(parent) || parent < 1
      || !/^[a-z][a-z0-9-]{0,63}$/.test(key) || !title.trim() || title.length > 255) throw new Error('Invalid GitLab story binding');
  const marker = `<!-- adp-story:${parent}:${key} -->`;
  let found: any;
  for (let page = 1; page <= 20; page++) {
    const issues = await gitlabApi<any[]>(`/issues?scope=all&state=all&per_page=100&page=${page}`);
    if (!Array.isArray(issues) || issues.length > 100) throw new Error('Invalid GitLab story inventory');
    for (const issue of issues) if ((issue.description ?? '').includes(marker)) {
      if (found) throw new Error('Duplicate GitLab story identity');
      found = issue;
    }
    if (issues.length < 100) break;
    if (page === 20) throw new Error('GitLab story inventory exceeds read bound');
  }
  const story = found ?? await gitlabApi('/issues', 'POST', {
    title, description: `ADP parent: ${parent}\n\n${description.replaceAll('@', '@\u200b')}\n\n${marker}`,
  });
  const links = await gitlabApi<any[]>(`/issues/${parent}/links?per_page=100`);
  if (!Array.isArray(links) || links.length >= 100) throw new Error('GitLab story links require pagination');
  const project = gitlabProject().projectId;
  if (!links.some(link => link.iid === story.iid && link.project_id === project)) {
    await gitlabApi(`/issues/${parent}/links`, 'POST', { target_project_id: project, target_issue_iid: story.iid, link_type: 'relates_to' });
  }
  return story;
}

export async function gitlabMergeRequests(branch: string): Promise<any[]> {
  return gitlabApi(`/merge_requests?state=opened&source_branch=${encodeURIComponent(branch)}`);
}

export async function publishedMergeRequest(branch: string, head: string | null, ready: boolean, base?: string) {
  for (const mr of await gitlabMergeRequests(branch)) {
    if (head !== null && mr.sha !== head || ready && (mr.draft || mr.work_in_progress) || base && mr.target_branch !== base) continue;
    const diffs = await gitlabApi<any[]>(`/merge_requests/${mr.iid}/diffs?per_page=100`);
    if (diffs.some(d => !/(?:^|\/)(?:adp-run-transcript|adp-run-report)\.md$/.test(d.new_path)
        && !d.new_path.startsWith('.adp/tasks/'))) return { url: mr.web_url as string, files: diffs.map(d => ({ path: d.new_path as string })) };
  }
  return undefined;
}
