/** Host-owned GitLab transport for the admitted Product repository. */
import { readFile } from 'node:fs/promises';

export interface GitlabHostContext { repository: string; repositoryId: string; providerInstance: string }

export function gitlabHost(context: GitlabHostContext, env = process.env, request = fetch) {
  const instance = new URL(context.providerInstance);
  if (instance.protocol !== 'https:' || instance.username || instance.password || instance.search || instance.hash
      || !/^[1-9][0-9]*$/.test(context.repositoryId)
      || !/^[\w.-]+(?:\/[\w.-]+)+$/.test(context.repository)
      || context.repository.split('/').some(part => part === '.' || part === '..')
      || env.ADP_GITLAB_INSTANCE !== context.providerInstance
      || env.ADP_GITLAB_PROJECT_ID !== context.repositoryId || env.TARGET_REPO !== context.repository) {
    throw new Error('GitLab host does not match the protected Product context');
  }
  const root = `/projects/${encodeURIComponent(context.repository)}`;
  async function api(path: string, signal: AbortSignal, body?: Record<string, unknown>): Promise<any> {
    // PlanningProvider supplies canonical encoded repository paths. Rewrite only
    // that exact project to its immutable ID; never accept another host/project.
    const suffix = path.slice(root.length);
    if (!path.startsWith(root) || !/^(?:|\/issues(?:\/[1-9][0-9]*(?:\/(?:notes|links|related_merge_requests))?)?)(?:\?[a-z0-9_=&-]+)?$/.test(suffix)
        || body && (!/^\/issues(?:\/[1-9][0-9]*\/links)?$/.test(suffix)
          || 'target_project_id' in body && ![context.repository, context.repositoryId].includes(String(body.target_project_id)))) {
      throw new Error('GitLab operation is outside the admitted project');
    }
    const token = (await readFile(env.ADP_GITLAB_TOKEN_FILE ?? '', 'utf8')).trim();
    if (!token) throw new Error('GitLab project credential unavailable');
    signal.throwIfAborted();
    const response = await request(`${context.providerInstance.replace(/\/$/, '')}/api/v4/projects/${context.repositoryId}${suffix}`, {
      method: body ? 'POST' : 'GET', redirect: 'error', signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
      headers: { 'PRIVATE-TOKEN': token, ...(body ? { 'content-type': 'application/json' } : {}) },
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
    if (!response.ok) { await response.body?.cancel(); throw new Error(`GitLab project operation failed (HTTP ${response.status})`); }
    const value = await response.json();
    // GitLab links can point to another project with the same issue IID.
    if (/^\/issues/.test(suffix) && !/\/notes(?:\?|$)/.test(suffix)) {
      const rows = /\/links$/.test(suffix) && body ? [value.source_issue, value.target_issue] : Array.isArray(value) ? value : [value];
      if (rows.some(row => !row || row.project_id !== Number(context.repositoryId))) throw new Error('GitLab response is outside the admitted project');
    }
    return value;
  }
  return {
    api,
    async identity(signal: AbortSignal) {
      const project = await api(root, signal);
      if (String(project.id) !== context.repositoryId || project.path_with_namespace !== context.repository || project.archived) {
        throw new Error('GitLab project identity changed');
      }
    },
    async issue(number: number, signal: AbortSignal) {
      if (!Number.isSafeInteger(number) || number < 1) throw new Error('Invalid GitLab issue');
      const issue = await api(`${root}/issues/${number}`, signal);
      const comments: Array<{ id: string; body: string; author: { login: string } }> = [];
      for (let page = 1; page <= 20; page++) {
        const notes = await api(`${root}/issues/${number}/notes?sort=asc&order_by=created_at&per_page=100&page=${page}`, signal);
        if (!Array.isArray(notes) || notes.length > 100) throw new Error('Invalid GitLab discussion');
        comments.push(...notes.filter(note => !note.system).map(note => ({ id: String(note.id), body: note.body, author: { login: note.author?.username ?? '' } })));
        if (notes.length < 100) {
          if (issue.iid !== number || issue.project_id !== Number(context.repositoryId)) throw new Error('GitLab issue binding changed');
          return { number, title: issue.title, body: issue.description ?? '', url: issue.web_url, state: issue.state, comments };
        }
      }
      throw new Error('GitLab discussion exceeds the admitted read bound');
    },
  };
}
