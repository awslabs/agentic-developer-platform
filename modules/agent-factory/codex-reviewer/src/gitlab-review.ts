/** GitLab implementation of the shared review controller's repository contract. */
import { gitlabApi, gitlabProject } from './gitlab.js';
import type { ChecksState, GitHubClient } from './github.js';
import { run } from './process.js';

export async function mergeAssignedGitlabReview(sha: string, method: 'squash' | 'merge', base: string): Promise<string> {
  const output = await run('python3', ['-m', 'lib.reviewer_merge', sha, method, base]);
  const result = JSON.parse(output.stdout);
  if (result.error) throw Object.assign(new Error(result.error), { code: result.error, retryable: result.retryable });
  if (result.contract_version !== 1 || result.head_sha !== sha || result.merged !== true || !/^[a-f0-9]{40}$/.test(result.merge_sha ?? '')) {
    throw new Error('GitLab merge outcome requires reconciliation');
  }
  return result.merge_sha;
}

export class GitlabReviewClient {
  constructor(readonly repository: string, readonly mergeRequest?: number,
    private readonly assignedMerge?: typeof mergeAssignedGitlabReview) {
    if (repository !== process.env.TARGET_REPO) throw new Error('GitLab reviewer repository mismatch');
  }
  private async mr(number: number) {
    if (number !== this.mergeRequest) throw new Error('GitLab reviewer MR mismatch');
    const value = await gitlabApi(`/merge_requests/${number}`);
    const project = gitlabProject().projectId;
    if (value.iid !== number || value.project_id !== project || value.source_project_id !== project || value.target_project_id !== project
        || !/^[a-f0-9]{40}$/.test(value.sha) || typeof value.source_branch !== 'string' || typeof value.target_branch !== 'string') {
      throw new Error('GitLab review target changed');
    }
    return value;
  }
  async getPullRequest(number: number): ReturnType<GitHubClient['getPullRequest']> {
    const mr = await this.mr(number);
    const base = await this.getBranch(mr.target_branch);
    return { number, state: mr.state === 'opened' ? 'open' : 'closed', merged: mr.state === 'merged',
      merge_commit_sha: mr.merge_commit_sha ?? mr.squash_commit_sha, html_url: mr.web_url,
      title: mr.title, body: mr.description, draft: mr.draft === true || mr.work_in_progress === true,
      mergeable: mr.has_conflicts ? false : mr.detailed_merge_status === 'mergeable' ? true : null,
      mergeable_state: mr.has_conflicts ? 'dirty' : mr.detailed_merge_status,
      head: { ref: mr.source_branch, sha: mr.sha, repo: { full_name: this.repository } },
      base: { ref: mr.target_branch, sha: base.commit.sha, repo: { full_name: this.repository } } };
  }
  async getBranch(ref: string) {
    const branch = await gitlabApi(`/repository/branches/${encodeURIComponent(ref)}`);
    if (branch.name !== ref || !/^[a-f0-9]{40}$/.test(branch.commit?.id)) throw new Error('GitLab branch identity changed');
    return { commit: { sha: branch.commit.id as string } };
  }
  async getIssue(number: number): ReturnType<GitHubClient['getIssue']> {
    const issue = await gitlabApi(`/issues/${number}`);
    if (issue.iid !== number || issue.project_id !== gitlabProject().projectId) throw new Error('GitLab issue identity changed');
    return { number, title: issue.title, body: issue.description, comments: issue.user_notes_count };
  }
  async updatePullRequestBody(number: number, body: string) {
    await this.mr(number);
    await gitlabApi(`/merge_requests/${number}`, 'PUT', { description: body });
  }
  async taskChecklists(number: number) {
    const notes = await gitlabApi<any[]>(`/issues/${number}/notes?sort=desc&per_page=100`);
    if (!Array.isArray(notes)) throw new Error('GitLab issue notes unavailable');
    return notes.filter(note => !note.system && typeof note.body === 'string' && note.body.includes('ADP task')).map(note => note.body);
  }
  async commentOnce(number: number, marker: string, body: string): Promise<boolean> {
    if (this.mergeRequest !== undefined && this.mergeRequest !== number) throw new Error('GitLab comment target mismatch');
    const target = `${this.mergeRequest === undefined ? 'issues' : 'merge_requests'}/${number}`;
    for (let page = 1; page <= 20; page++) {
      const notes = await gitlabApi<any[]>(`/${target}/notes?per_page=100&page=${page}`);
      if (!Array.isArray(notes)) throw new Error('GitLab notes unavailable');
      if (notes.some(note => typeof note.body === 'string' && note.body.includes(marker))) return false;
      if (notes.length < 100) { await gitlabApi(`/${target}/notes`, 'POST', { body: marker + '\n' + body }); return true; }
    }
    throw new Error('GitLab comment reconciliation exceeds read bound');
  }
  async publishReadOnlyVerdict(number: number, sha: string, event: string, body: string) {
    if ((await this.mr(number)).sha !== sha) throw new Error('GitLab review head changed before publication');
    // A native note records findings; it does not assert a GitLab approval.
    const note = await gitlabApi(`/merge_requests/${number}/notes`, 'POST', {
      body: `${body}\n\nSource verdict: ${event}. This note does not grant GitLab approval or merge the MR.`,
    });
    if (!Number.isSafeInteger(note.id) || note.id < 1 || typeof note.body !== 'string' || !note.body.includes(body)) {
      throw new Error('GitLab verdict publication unverified');
    }
    return { verdict_recorded: true, state: 'COMMENTED', commit_id: sha, review_id: note.id };
  }
  async checks(sha: string): Promise<ChecksState> {
    const mr = await this.mr(this.mergeRequest!);
    if (mr.sha !== sha) throw new Error('GitLab MR moved while reading pipelines');
    const pipelines = await gitlabApi<any[]>(`/merge_requests/${mr.iid}/pipelines?per_page=100`);
    if (!Array.isArray(pipelines)) throw new Error('GitLab pipelines unavailable');
    const current = pipelines.filter(pipeline => pipeline.sha === sha).sort((a, b) => b.id - a.id)[0];
    if (!current) {
      // A push can be visible before GitLab creates its pipeline. Existing MR
      // pipelines establish CI; never treat an unobserved repaired head as a
      // repository with no checks and merge it early.
      if (pipelines.length) return { ready: false, failing: [], pending: ['GitLab pipeline for current head'], total: 1,
        observations: [{ name: 'GitLab pipeline', status: 'in_progress', conclusion: null }] };
      return { ready: false, failing: [], pending: [], total: 0, observations: [] };
    }
    const jobs: any[] = [];
    for (let page = 1; page <= 20; page++) {
      const values = await gitlabApi<any[]>(`/pipelines/${current.id}/jobs?include_retried=false&per_page=100&page=${page}`);
      if (!Array.isArray(values)) throw new Error('GitLab pipeline jobs unavailable');
      jobs.push(...values);
      if (values.length < 100) break;
      if (page === 20) throw new Error('GitLab pipeline job inventory incomplete');
    }
    const failing: string[] = [], pending: string[] = [];
    const observations = jobs.map(job => {
      const complete = ['success', 'failed', 'canceled', 'skipped'].includes(job.status) || job.status === 'manual' && job.allow_failure;
      if (!job.allow_failure && ['failed', 'canceled'].includes(job.status)) failing.push(job.name);
      else if (!complete) pending.push(job.name);
      return { name: String(job.name), status: complete ? 'completed' : 'in_progress',
        conclusion: complete ? job.status === 'success' ? 'success' : job.allow_failure ? 'neutral' : job.status : null,
        details_url: job.web_url };
    });
    if (['failed', 'canceled'].includes(current.status)) failing.push('GitLab pipeline');
    else if (current.status !== 'success') pending.push('GitLab pipeline');
    observations.push({ name: 'GitLab pipeline', status: ['success', 'failed', 'canceled'].includes(current.status) ? 'completed' : 'in_progress',
      conclusion: current.status === 'success' ? 'success' : null, details_url: current.web_url });
    return { ready: current.status === 'success' && !failing.length && !pending.length, failing, pending, total: observations.length, observations };
  }
  async queueEntry(_node: string, _sha: string): Promise<string | null> {
    throw new Error('GitLab merge trains require a separately supported adapter');
  }
  async enqueue(_node: string, _sha: string, _operation: string): Promise<void> {
    throw new Error('GitLab merge trains require a separately supported adapter');
  }
  async mergeReviewed(number: number, sha: string, method: 'squash' | 'merge' | 'rebase', base: string): Promise<string> {
    if (!this.assignedMerge || number !== this.mergeRequest || !/^[a-f0-9]{40}$/.test(sha) || !/^[a-f0-9]{40}$/.test(base)) {
      throw new Error('GitLab reviewer merge assignment mismatch');
    }
    if (method === 'rebase') throw new Error('GitLab merge method unavailable');
    return this.assignedMerge(sha, method, base);
  }
  async merge(number: number, sha: string, method?: "squash" | "merge" | "rebase"): Promise<string> {
    if (method === 'rebase') throw new Error('GitLab merge method unavailable');
    if (number !== this.mergeRequest || !/^[a-f0-9]{40}$/.test(sha)) throw new Error('GitLab reviewer MR mismatch');
    if (this.assignedMerge) throw new Error('Assigned GitLab merge requires the inspected base');
    const mr = await this.mr(number);
    if (mr.state === 'merged' && mr.sha === sha && (mr.merge_commit_sha || mr.squash_commit_sha)) return mr.merge_commit_sha || mr.squash_commit_sha;
    // GitLab evaluates current approval rules, discussions, permissions and
    // pipeline requirements. Never request a bypass or a deferred merge.
    if (mr.state !== 'opened' || mr.sha !== sha || mr.draft || mr.work_in_progress || mr.detailed_merge_status !== 'mergeable') {
      throw new Error('GitLab merge requirements are not satisfied');
    }
    const result = await gitlabApi(`/merge_requests/${number}/merge`, 'PUT', { sha, ...(method ? { squash: method === 'squash' } : {}), auto_merge: false });
    const commit = result.merge_commit_sha || result.squash_commit_sha;
    if (result.state !== 'merged' || result.sha !== sha || !/^[a-f0-9]{40}$/.test(commit ?? '')) throw new Error('GitLab merge outcome requires reconciliation');
    return commit;
  }
}
