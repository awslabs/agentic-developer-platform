/** Typed GitLab CI recovery tools; the scope is frozen by the protected gateway. */
import { createHash, randomUUID } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { z } from 'zod';
import { setTimeout as delay } from 'node:timers/promises';
import type { HostTool } from './tool-server.js';
import type { GitlabHostContext } from './gitlab-host.js';

export const operationsScope = z.strictObject({
  issue: z.number().int().positive(), ref: z.string().min(1).max(200), base_sha: z.string().regex(/^[a-f0-9]{40}$/),
  paths: z.array(z.string().min(1).max(240)).min(1).max(32), retry_job_ids: z.array(z.number().int().positive()).max(16),
  acceptance_jobs: z.array(z.string().min(1).max(200)).min(1).max(16), allow_merge: z.boolean(), expires_at: z.iso.datetime({ offset: true }),
});
type Scope = z.infer<typeof operationsScope>;
type Context = GitlabHostContext & { issue: number; operations: Scope };
const sha = z.string().regex(/^[a-f0-9]{64}$/);
const id = z.number().int().positive();

export function gitlabOperations(context: Context, invocation: string,
  journal: (name: string, args: Record<string, unknown>, work: () => Promise<string>, signal: AbortSignal) => Promise<string>,
  progress: (text: string, detail: any) => void, request = fetch) {
  const scope = operationsScope.parse(context.operations);
  if (scope.issue !== context.issue || !/^[a-zA-Z0-9-]{1,128}$/.test(invocation)) throw new Error('GitLab operations binding mismatch');
  const branch = `agent/codex-issue-${scope.issue}-${invocation.slice(0, 8)}`;
  const base = `${context.providerInstance}/api/v4/projects/${context.repositoryId}`;
  const pending = new Map<string, { content: string; action: string; last_commit_id?: string }>();
  let workingSha = scope.base_sha;
  let mergeSha: string | undefined;
  let mergeRequest: number | undefined;
  const retries = new Set<number>();
  const current = () => { if (Date.parse(scope.expires_at) <= Date.now()) throw new Error('GitLab operations scope expired'); };
  const exactPath = (path: string) => {
    if (!scope.paths.includes(path) || path.startsWith('/') || path.includes('\\') || path.split('/').some(p => ['', '.', '..', '.git'].includes(p))) {
      throw new Error('File is outside registered repair scope');
    }
    return path;
  };
  async function api(path: string, signal: AbortSignal, method = 'GET', body?: object, allowMissing = false): Promise<any> {
    current(); signal.throwIfAborted();
    const token = (await readFile(process.env.ADP_GITLAB_TOKEN_FILE ?? '', 'utf8')).trim();
    if (!token) throw new Error('GitLab credential unavailable');
    const response = await request(base + path, { method, redirect: 'error', signal: AbortSignal.any([signal, AbortSignal.timeout(30000)]),
      headers: { 'PRIVATE-TOKEN': token, 'content-type': 'application/json' }, ...(body ? { body: JSON.stringify(body) } : {}) });
    if (allowMissing && response.status === 404) { await response.body?.cancel(); return null; }
    if (!response.ok) { await response.body?.cancel(); throw new Error(`GitLab recovery operation failed (HTTP ${response.status})`); }
    const reader = response.body!.getReader(); const chunks: Uint8Array[] = []; let size = 0;
    try {
      while (true) {
        const next = await reader.read(); if (next.done) break;
        size += next.value.length;
        if (size > 1048576) throw new Error('GitLab evidence exceeds read bound');
        chunks.push(next.value);
      }
    } finally { await reader.cancel(); }
    const text = Buffer.concat(chunks).toString('utf8');
    if (path.endsWith('/trace')) return text.slice(-20000).split(token).join('[REDACTED]')
      .replace(/((?:authorization|private-token|password|secret|access[_-]?token)\s*[:=]\s*)[^\s]+/gi, '$1[REDACTED]')
      .replace(/glpat-[A-Za-z0-9_-]+/g, '[REDACTED]');
    return JSON.parse(text);
  }
  async function list(path: string, signal: AbortSignal) {
    const values = await api(path + (path.includes('?') ? '&' : '?') + 'per_page=100', signal);
    if (!Array.isArray(values) || values.length >= 100) throw new Error('GitLab evidence inventory incomplete');
    return values;
  }
  async function pipeline(number: number, signal: AbortSignal) {
    const value = await api(`/pipelines/${number}`, signal);
    if (value.id !== number || value.project_id !== Number(context.repositoryId)
        || ![scope.ref, branch].includes(value.ref) || ![scope.base_sha, workingSha, mergeSha].includes(value.sha)) throw new Error('Pipeline is outside recovery scope');
    return value;
  }
  async function latest(ref: string, commit: string, signal: AbortSignal) {
    const rows = await api(`/pipelines?ref=${encodeURIComponent(ref)}&sha=${commit}&per_page=20`, signal);
    if (!Array.isArray(rows)) throw new Error('Pipeline inventory unavailable');
    const found = rows.filter(row => row.sha === commit && row.ref === ref).sort((a,b) => b.id-a.id)[0];
    return found ? pipeline(found.id, signal) : null;
  }
  async function jobs(number: number, signal: AbortSignal) { await pipeline(number, signal); return list(`/pipelines/${number}/jobs?include_retried=false`, signal); }
  async function mr(signal: AbortSignal) {
    if (!mergeRequest) throw new Error('No repair MR has been published');
    const value = await api(`/merge_requests/${mergeRequest}`, signal);
    if (value.iid !== mergeRequest || value.source_project_id !== Number(context.repositoryId) || value.target_project_id !== Number(context.repositoryId)
        || value.source_branch !== branch || value.target_branch !== scope.ref || value.sha !== workingSha) throw new Error('Repair MR identity changed');
    return value;
  }
  async function target(signal: AbortSignal) {
    const value = await api(`/repository/branches/${encodeURIComponent(scope.ref)}`, signal);
    if (value.name !== scope.ref || !/^[a-f0-9]{40}$/.test(value.commit?.id)) throw new Error('Target branch unavailable');
    return value.commit.id as string;
  }
  async function file(path: string, signal: AbortSignal) {
    exactPath(path);
    if (pending.has(path)) return { content: pending.get(path)!.content, last_commit_id: pending.get(path)!.last_commit_id };
    const raw = await api(`/repository/files/${encodeURIComponent(path)}?ref=${workingSha}`, signal, 'GET', undefined, true);
    if (!raw) return null;
    if (raw.file_path !== path || raw.encoding !== 'base64' || raw.size > 262144) throw new Error('Repair source unavailable or too large');
    return { content: Buffer.from(raw.content, 'base64').toString('utf8'), last_commit_id: raw.last_commit_id };
  }
  const hash = (text: string) => createHash('sha256').update(text).digest('hex');
  const definitions: HostTool[] = [
    { name: 'gitlab_ops_scope', description: 'Read the registered source, exact repair paths, permitted job retries and required CI evidence.', capability: 'actions.read', readOnly: true, input: z.object({}) },
    { name: 'gitlab_ops_pipelines', description: 'Observe the latest pipelines for the approved source and repair commits.', capability: 'actions.read', readOnly: true, input: z.object({}) },
    { name: 'gitlab_ops_wait', description: 'Wait up to 60 seconds for a bound pipeline state to change.', capability: 'actions.read', readOnly: true, input: z.object({ pipeline_id: id }) },
    { name: 'gitlab_ops_jobs', description: 'Read actual jobs for one bound pipeline.', capability: 'actions.read', readOnly: true, input: z.object({ pipeline_id: id }) },
    { name: 'gitlab_ops_log', description: 'Read a bounded redacted job log from an in-scope pipeline.', capability: 'actions.read', readOnly: true, input: z.object({ job_id: id }) },
    { name: 'gitlab_ops_retry', description: 'Retry an explicitly registered failed job once; no new pipeline, variables or deployment inputs.', capability: 'actions.write', readOnly: false, input: z.object({ job_id: id }) },
    { name: 'gitlab_ops_read', description: 'Read an exact registered file and its digest, with optional line range.', capability: 'repository.read', readOnly: true, input: z.object({ path: z.string(), start_line: id.optional(), max_lines: z.number().int().min(1).max(150).optional() }) },
    { name: 'gitlab_ops_write', description: 'Stage an exact registered file repair against the full digest returned by read; null for a new file.', capability: 'repository.write', readOnly: false, input: z.object({ path: z.string(), expected_sha256: sha.nullable(), content: z.string().max(32768) }) },
    { name: 'gitlab_ops_publish', description: 'Publish staged repair files on the invocation branch and create its MR; native CI runs normally.', capability: 'change.create', readOnly: false, input: z.object({ title: z.string().min(1).max(200), body: z.string().min(1).max(8000) }) },
    { name: 'gitlab_ops_status', description: 'Observe the actual repair MR, pipeline, and native merge requirements.', capability: 'actions.read', readOnly: true, input: z.object({}) },
    { name: 'gitlab_ops_merge', description: 'Merge only if registered scope permits it, the target is unchanged, and native CI/approval requirements pass.', capability: 'change.merge', readOnly: false, input: z.object({}) },
  ];
  return { definitions,
    async execute(name: string, input: Record<string, unknown>, signal: AbortSignal) {
      const tool = definitions.find(t => t.name === name); if (!tool) throw new Error('Unknown GitLab recovery tool');
      const args = tool.input.strict().parse(input) as any;
      const activity = { id: randomUUID(), category: 'tool', state: 'running' }; progress(`GitLab CI: ${name}`, activity);
      const content = await journal(name, args, async () => {
        current();
        if (name === 'gitlab_ops_scope') return JSON.stringify(scope);
        if (name === 'gitlab_ops_pipelines') return JSON.stringify({ target: await latest(scope.ref, mergeSha ?? scope.base_sha, signal), repair: workingSha !== scope.base_sha ? await latest(branch, workingSha, signal) : null });
        if (name === 'gitlab_ops_wait') {
          const initial = await pipeline(args.pipeline_id, signal); let value = initial;
          for (let n = 0; n < 12 && !['success', 'failed', 'canceled', 'skipped'].includes(value.status); n++) {
            await delay(5000, undefined, { signal }); value = await pipeline(args.pipeline_id, signal);
            if (value.status !== initial.status) break;
          }
          return JSON.stringify(value);
        }
        if (name === 'gitlab_ops_jobs') return JSON.stringify(await jobs(args.pipeline_id, signal));
        if (name === 'gitlab_ops_log' || name === 'gitlab_ops_retry') {
          const job = await api(`/jobs/${args.job_id}`, signal);
          if (job.id !== args.job_id) throw new Error('Job identity changed');
          await pipeline(job.pipeline.id, signal);
          if (name === 'gitlab_ops_log') return JSON.stringify({ job_id: job.id, log_tail: await api(`/jobs/${job.id}/trace`, signal) });
          if (!scope.retry_job_ids.includes(job.id) || retries.has(job.id) || job.status !== 'failed' || job.pipeline.sha !== scope.base_sha || job.environment) throw new Error('Job retry is outside registered scope');
          retries.add(job.id);
          const receipt = await api(`/jobs/${job.id}/retry`, signal, 'POST', {});
          return JSON.stringify({ job_id: receipt.id, pipeline_id: receipt.pipeline?.id, status: receipt.status });
        }
        if (name === 'gitlab_ops_read' || name === 'gitlab_ops_write') {
          const before = await file(args.path, signal), digest = before ? hash(before.content) : null;
          if (name === 'gitlab_ops_read') return JSON.stringify({ path: args.path, sha256: digest,
            content: before?.content.split('\n').slice((args.start_line ?? 1)-1, (args.start_line ?? 1)-1+(args.max_lines ?? 100)).join('\n') ?? null });
          if (digest !== args.expected_sha256) throw new Error('Repair file changed; read its current digest');
          pending.set(args.path, { content: args.content, action: pending.get(args.path)?.action ?? (before ? 'update' : 'create'), last_commit_id: before?.last_commit_id });
          return JSON.stringify({ staged: true, path: args.path, sha256: hash(args.content) });
        }
        if (name === 'gitlab_ops_publish') {
          if (!pending.size || await target(signal) !== scope.base_sha) throw new Error('Repair is empty or approved target moved');
          const remote = await api(`/repository/branches/${encodeURIComponent(branch)}`, signal, 'GET', undefined, true);
          if (remote && remote.commit?.id !== workingSha) throw new Error('Repair branch changed; reconcile before publication');
          const commit = await api('/repository/commits', signal, 'POST', { branch, ...(remote ? {} : { start_sha: scope.base_sha }),
            commit_message: args.title, actions: [...pending].map(([file_path, action]) => ({ file_path, ...action })) });
          if (!/^[a-f0-9]{40}$/.test(commit.id) || !Array.isArray(commit.parent_ids) || commit.parent_ids.length !== 1 || commit.parent_ids[0] !== workingSha) throw new Error('Repair commit parent or outcome requires reconciliation');
          workingSha = commit.id; pending.clear();
          const matches = await list(`/merge_requests?scope=all&source_branch=${encodeURIComponent(branch)}`, signal);
          if (matches.length > 1) throw new Error('Repair MR identity ambiguous');
          const change = matches[0] ?? await api('/merge_requests', signal, 'POST', { source_branch: branch, target_branch: scope.ref,
            title: args.title, description: `${args.body}\n\nCloses #${scope.issue}\n\n<!-- adp-gitlab-operations:${invocation} -->`, remove_source_branch: false });
          mergeRequest = change.iid;
          return JSON.stringify(await mr(signal));
        }
        if (name === 'gitlab_ops_status') return JSON.stringify({ merge_request: await mr(signal), pipeline: await latest(branch, workingSha, signal) });
        if (name === 'gitlab_ops_merge') {
          const change = await mr(signal), run = await latest(branch, workingSha, signal);
          if (!scope.allow_merge || change.state !== 'opened' || change.draft || change.detailed_merge_status !== 'mergeable'
              || await target(signal) !== scope.base_sha || run?.status !== 'success') return JSON.stringify({ blocked: true, reason: 'Registered/native merge requirements are not satisfied', merge_status: change.detailed_merge_status, pipeline_status: run?.status });
          const result = await api(`/merge_requests/${mergeRequest}/merge`, signal, 'PUT', { sha: workingSha, auto_merge: false });
          mergeSha = result.merge_commit_sha || result.squash_commit_sha;
          if (result.state !== 'merged' || !/^[a-f0-9]{40}$/.test(mergeSha ?? '')) throw new Error('Merge outcome requires reconciliation');
          return JSON.stringify({ merged: true, merge_sha: mergeSha, url: result.web_url });
        }
        throw new Error('GitLab recovery tool unavailable');
      }, signal);
      progress(`GitLab CI: ${name} completed`, { ...activity, state: 'completed' });
      return { status: 'confirmed' as const, content };
    },
    async verify(signal: AbortSignal) {
      if (pending.size || mergeRequest && !mergeSha) throw new Error('Repair has not reached the registered target');
      const commit = mergeSha ?? scope.base_sha;
      if (await target(signal) !== commit) throw new Error('Recovery target moved before verification');
      const run = await latest(scope.ref, commit, signal);
      if (!run || run.status !== 'success') throw new Error('Target CI verification is still pending or failed');
      const actual = await jobs(run.id, signal);
      const accepted = scope.acceptance_jobs.map(name => actual.find(job => job.name === name && job.status === 'success'));
      if (accepted.some(job => !job)) throw new Error('Required CI acceptance jobs have not passed');
      return { source_sha: commit, pipeline_id: run.id, pipeline_url: run.web_url, jobs: accepted.map(job => ({ id: job.id, name: job.name, status: job.status, url: job.web_url })), merge_request: mergeRequest ?? null };
    },
  };
}
