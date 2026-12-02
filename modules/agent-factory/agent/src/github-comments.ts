/**
 * Live Status Comment — edit-in-place progress updates on GitHub issues.
 *
 * Posts an initial "live status" comment when the agent starts, then PATCHes
 * it in-place as stages transition. Rate-limited to max 1 update per 5s to
 * avoid GitHub secondary rate limits.
 *
 * Design reference: docs/hosted-platform-design.md §Live progress UX (Phase 1)
 */

import { validateBaseUrl } from './lib/url-guard';
import { truncateUtf8 } from './reporting-text';
import { containsSecret } from './experience-save-hook';

// ─── Types ───────────────────────────────────────────────────────────────────

/** Status of a single stage in the pipeline. */
export type StageStatus = 'pending' | 'in_progress' | 'complete' | 'skipped';

export interface StageDefinition {
  /** Human-readable label, e.g. "Research" */
  label: string;
  /** Current status */
  status: StageStatus;
  /** Epoch ms when this stage started (set on transition to in_progress) */
  startedAt?: number;
  /** Epoch ms when this stage completed */
  completedAt?: number;
}

export interface CommentTransport {
  post(body: string): Promise<number>;
  update(id: number, body: string): Promise<void>;
  url(id: number): string;
}

export interface LiveStatusCommentOptions {
  /** Optional progress sink: retain updates for later retry without failing the run. */
  bestEffort?: boolean;
  transport?: CommentTransport;
  publicationLabel?: string;
  /** GitHub API base URL (default: https://api.github.com) */
  apiBaseUrl?: string;
  /** Repository owner */
  owner: string;
  /** Repository name */
  repo: string;
  /** Issue number to post on */
  issueNumber: number;
  /** GitHub token (installation token or PAT) */
  token: string;
  /** Minimum interval between PATCH calls in ms (default: 5000) */
  minUpdateIntervalMs?: number;
  /** Optional logger function */
  log?: (level: string, message: string) => void;
}

export interface SuccessSummary {
  prUrl?: string;
  artifacts?: string[];
  durationMs?: number;
  /** Optional additional markdown to append */
  details?: string;
}

export interface FailureSummary {
  error: string;
  stackExcerpt?: string;
  suggestedNextSteps?: string[];
  durationMs: number;
}

// ─── Rendering helpers ───────────────────────────────────────────────────────

function stageCheckbox(status: StageStatus): string {
  switch (status) {
    case 'complete': return '[x]';
    case 'in_progress': return '[~]';
    case 'skipped': return '[ ]';
    case 'pending':
    default: return '[ ]';
  }
}

function formatElapsed(ms: number): string {
  if (ms < 1000) return '<1s';
  const seconds = Math.floor(ms / 1000);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  const remainSec = seconds % 60;
  if (minutes < 60) return `${minutes}m ${remainSec}s`;
  const hours = Math.floor(minutes / 60);
  const remainMin = minutes % 60;
  return `${hours}h ${remainMin}m`;
}

function relativeTime(epochMs: number, now: number): string {
  const diff = now - epochMs;
  if (diff < 1000) return 'just now';
  const seconds = Math.floor(diff / 1000);
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ago`;
}

function formatDuration(ms: number): string {
  return formatElapsed(ms);
}

// ─── LiveStatusComment class ─────────────────────────────────────────────────

export class LiveStatusComment {
  private readonly options: Required<Pick<LiveStatusCommentOptions, 'apiBaseUrl' | 'minUpdateIntervalMs'>> & LiveStatusCommentOptions;
  private stages: StageDefinition[];
  private commentId: number | null = null;
  private lastUpdateTime = 0;
  private pendingUpdate: ReturnType<typeof setTimeout> | null = null;
  private runStartTime: number;
  private latestMessage = '';
  private latestExplanation = '';
  private implementationPlan = '';
  private taskChecklist = '';
  private taskPlanProgress = '';
  private explanationAt = '';
  private activityLog: string[] = [];
  private static readonly MAX_ACTIVITY_LINES = 10;
  private heartbeat: ReturnType<typeof setInterval> | null = null;
  private finished = false;
  private inFlightUpdates = new Set<Promise<void>>();
  private postRequested = false;
  private retryAt = 0;
  private publicationFailures = 0;

  constructor(stages: StageDefinition[], options: LiveStatusCommentOptions) {
    this.stages = stages.map(s => ({ ...s }));
    this.options = {
      apiBaseUrl: 'https://api.github.com',
      minUpdateIntervalMs: 5000,
      ...options,
    };
    // SSRF guard: validateBaseUrl returns the normalized origin, breaking
    // semgrep's taint path from options.apiBaseUrl → fetch() (#3582, #3713)
    this.options.apiBaseUrl = validateBaseUrl(this.options.apiBaseUrl);
    if (this.options.apiBaseUrl !== 'https://api.github.com') {
      throw new Error('Live status comments require the GitHub API origin');
    }
    if (!this.options.transport && (!/^[a-z\d](?:[a-z\d-]*[a-z\d])?$/i.test(this.options.owner) ||
        this.options.owner.length > 39 ||
        !/^[a-z\d_.-]+$/i.test(this.options.repo) ||
        this.options.repo === '.' || this.options.repo === '..' ||
        !Number.isSafeInteger(this.options.issueNumber) || this.options.issueNumber < 1)) {
      throw new Error('Live status comments require a valid GitHub repository and issue');
    }
    this.runStartTime = Date.now();
    this.heartbeat = setInterval(() => {
      if (this.postRequested) this.scheduleUpdate();
    }, 30_000);
    this.heartbeat.unref?.();
  }

  /** Returns the comment ID once posted (null before post()). */
  getCommentId(): number | null {
    return this.commentId;
  }

  getCommentUrl(): string | null {
    if (this.commentId && this.options.transport) return this.options.transport.url(this.commentId);
    return this.commentId
      ? `https://github.com/${this.options.owner}/${this.options.repo}/issues/${this.options.issueNumber}#issuecomment-${this.commentId}`
      : null;
  }

  getDurationMs(): number {
    return Date.now() - this.runStartTime;
  }

  /** Returns a shallow copy of current stages (for testing/inspection). */
  getStages(): StageDefinition[] {
    return this.stages.map(s => ({ ...s }));
  }

  /**
   * Post the initial live status comment. Must be called once before
   * any stage transitions.
   */
  async post(): Promise<number | null> {
    this.postRequested = true;
    if (this.options.bestEffort) await this.updateComment(this.renderBody());
    else await this.createComment(this.renderBody());
    return this.commentId;
  }

  private async createComment(body: string): Promise<void> {
    if (this.options.transport) {
      this.commentId = await this.options.transport.post(body);
      this.lastUpdateTime = Date.now();
      return;
    }
    const resp = await this.apiRequest('POST', this.commentsUrl(), { body });
    if (!resp.ok) {
      this.deferUntil(resp);
      throw new Error(`Failed to post status comment: ${resp.status}`);
    }
    const data = await resp.json() as { id: number };
    this.commentId = data.id;
    this.lastUpdateTime = Date.now();
    this.log('INFO', `Live status comment posted: id=${this.commentId}`);
  }

  /**
   * Append a one-line activity entry (tool call, status note) to the rolling
   * recent-activity log. Triggers a rate-limited comment update.
   */
  appendActivity(line: string): void {
    const ts = new Date().toISOString().slice(11, 19);
    this.activityLog.push(`${ts}  ${line}`);
    if (this.activityLog.length > LiveStatusComment.MAX_ACTIVITY_LINES) {
      this.activityLog.shift();
    }
    this.scheduleUpdate();
  }

  /** A task list is a progress snapshot, separate from the rolling tool log. */
  setTaskChecklist(text: string): void {
    if (this.finished || !text.trim()) return;
    if (containsSecret(text) || Object.entries(process.env).some(([key, value]) =>
      /TOKEN|SECRET|PASSWORD|PRIVATE_KEY|ACCESS_KEY|API_KEY/.test(key) && value && value.length >= 8 && text.includes(value))) {
      text = '[Checklist omitted because it contains credential-like content.]';
    }
    const states: Record<string, string> = { '☑': 'Completed', '☐': 'Not started', '▶': 'In progress', '⛔': 'Blocked' };
    this.taskPlanProgress = truncateUtf8([...text.matchAll(/^\*\*([☑☐▶⛔]) Plan `[^`]+` — (.+)\*\*$/gm)]
      .map(parent => `- **${parent[2]}** — ${states[parent[1]]}`).join('\n'), 8 * 1024, '\n_Plan progress shortened for display._');
    const checklist = truncateUtf8(text.trim(), 8 * 1024, '\n[Checklist shortened for display.]');
    if (checklist === this.taskChecklist) return;
    this.taskChecklist = checklist;
    this.scheduleUpdate();
  }

  private checklistLines(): string[] {
    if (!this.taskChecklist) return [];
    // Keep the outcome steps readable in GitHub; detailed task IDs and evidence
    // remain available without dominating every progress or closure update.
    if (!this.taskPlanProgress.length) return ['', '<details><summary>Detailed task checklist</summary>', '', '### Task checklist', '', this.taskChecklist, '', '</details>'];
    return ['', '### Implementation progress', '', this.taskPlanProgress,
      '', '<details><summary>Detailed tasks and evidence</summary>', '', '### Task checklist', '', this.taskChecklist, '', '</details>'];
  }

  /** Retain the first explicit implementation plan while progress changes. */
  setImplementationPlan(text: string): void {
    if (this.finished || this.implementationPlan || !text.trim()) return;
    this.implementationPlan = truncateUtf8(text.trim(), 8 * 1024, '\n\n_Plan shortened for this display._');
    this.scheduleUpdate();
  }

  private planLines(collapsed = false): string[] {
    if (!this.implementationPlan) return [];
    return collapsed
      ? ['', '<details><summary>Original implementation plan</summary>', '', this.implementationPlan, '', '</details>']
      : ['', '### Implementation plan', '', this.implementationPlan];
  }

  /** Keep the latest authored explanation visible, separate from tool/heartbeat activity. */
  setExplanation(text: string): void {
    if (this.finished || !text.trim()) return;
    const excerpt = truncateUtf8(text.trim(), 16 * 1024,
      '\n\n_Explanation shortened for this GitHub display._');
    if (excerpt === this.latestExplanation) return;
    this.latestExplanation = excerpt;
    this.explanationAt = new Date().toISOString();
    this.scheduleUpdate();
  }

  /**
   * Transition a stage to a new status. Triggers a rate-limited comment update.
   */
  transition(stageIndex: number, status: StageStatus, message?: string): void {
    if (stageIndex < 0 || stageIndex >= this.stages.length) return;

    const stage = this.stages[stageIndex];
    stage.status = status;
    const now = Date.now();

    if (status === 'in_progress' && !stage.startedAt) {
      stage.startedAt = now;
    }
    if (status === 'complete' || status === 'skipped') {
      stage.completedAt = now;
    }

    if (message) {
      this.latestMessage = message;
    }

    this.scheduleUpdate();
  }

  /**
   * Mark the run as successful and replace the comment with a final summary.
   */
  async finalizeSuccess(summary: SuccessSummary): Promise<void> {
    this.finished = true;
    this.cancelPendingUpdate();
    if (this.heartbeat) { clearInterval(this.heartbeat); this.heartbeat = null; }
    await Promise.allSettled([...this.inFlightUpdates]);
    const lines: string[] = [
      '## Agent run ended',
      '',
      `**Duration**: ${formatDuration(summary.durationMs ?? this.getDurationMs())}`,
      '',
      summary.details || 'No outcome report was provided. Task completion has not been verified.',
    ];
    lines.push(...this.checklistLines(), ...this.planLines(true));
    if (summary.prUrl) {
      lines.push(`**${this.options.publicationLabel ?? "PR"}**: ${summary.prUrl}`);
    }
    if (!summary.details) lines.push(...this.explanationLines());
    if (summary.artifacts && summary.artifacts.length > 0) {
      lines.push('', '**Artifacts**:');
      for (const a of summary.artifacts) {
        lines.push(`- ${a}`);
      }
    }
    // Include stage summary
    lines.push('', '<details><summary>Run stages</summary>', '');
    for (const stage of this.stages) {
      const elapsed = stage.startedAt && stage.completedAt
        ? ` (${formatElapsed(stage.completedAt - stage.startedAt)})`
        : '';
      const suffix = stage.status === 'skipped' ? ' (skipped)'
        : stage.status === 'pending' ? ' (not run)'
        : stage.status === 'in_progress' ? ' (completion not recorded)' : '';
      lines.push(`- ${stageCheckbox(stage.status)} ${stage.label}${elapsed}${suffix}`);
    }
    lines.push('', '</details>');
    await this.updateComment(lines.join('\n'));
  }

  /** Stop progress reporting while the supervisor completes abort finalization. */
  async finalizeAbortRequested(): Promise<void> {
    this.finished = true;
    this.cancelPendingUpdate();
    if (this.heartbeat) { clearInterval(this.heartbeat); this.heartbeat = null; }
    await Promise.allSettled([...this.inFlightUpdates]);
    await this.updateComment([
      '## Agent stopping', '',
      'An operator requested an abort. Finalization is in progress; the final run status will confirm the outcome.',
      ...this.checklistLines(),
      ...this.explanationLines(),
    ].join('\n'));
  }

  /**
   * Mark the run as failed and replace the comment with a failure summary.
   */
  async finalizeFailure(summary: FailureSummary): Promise<void> {
    this.finished = true;
    this.cancelPendingUpdate();
    if (this.heartbeat) { clearInterval(this.heartbeat); this.heartbeat = null; }
    await Promise.allSettled([...this.inFlightUpdates]);
    const lines: string[] = [
      '## Agent Failed',
      '',
      `**Duration**: ${formatDuration(summary.durationMs)}`,
      '',
      '**Error**:',
      '```',
      summary.error.substring(0, 1000),
      '```',
    ];
    if (summary.stackExcerpt) {
      lines.push('', '<details><summary>Stack trace</summary>', '', '```', summary.stackExcerpt.substring(0, 2000), '```', '', '</details>');
    }
    if (summary.suggestedNextSteps && summary.suggestedNextSteps.length > 0) {
      lines.push('', '**Suggested next steps**:');
      for (const step of summary.suggestedNextSteps) {
        lines.push(`- ${step}`);
      }
    }
    lines.push(...this.explanationLines(), ...this.checklistLines(), ...this.planLines(true));
    // Include stage summary showing where it failed
    lines.push('', '### Stages');
    for (const stage of this.stages) {
      const checkbox = stageCheckbox(stage.status);
      const elapsed = stage.startedAt
        ? ` (${formatElapsed((stage.completedAt || Date.now()) - stage.startedAt)})`
        : '';
      const suffix = stage.status === 'in_progress' ? ' **FAILED HERE**' : '';
      lines.push(`- ${checkbox} ${stage.label}${elapsed}${suffix}`);
    }
    await this.updateComment(lines.join('\n'));
  }

  /**
   * Force an immediate update (bypasses rate limit). Use sparingly.
   */
  async flush(): Promise<void> {
    if (this.finished) return;
    this.cancelPendingUpdate();
    if (this.postRequested) {
      await this.updateComment(this.renderBody());
    }
  }

  // ─── Private ─────────────────────────────────────────────────────────────

  private explanationLines(): string[] {
    return this.latestExplanation && this.latestExplanation !== this.implementationPlan
      ? ['', '### Agent explanation', '', `_Reported ${this.explanationAt}_`, '', this.latestExplanation]
      : [];
  }

  private renderBody(): string {
    const now = Date.now();
    const elapsed = formatElapsed(now - this.runStartTime);
    const lines: string[] = [
      `## Agent running — ${elapsed} elapsed (updated ${new Date(now).toISOString().slice(11, 19)} UTC)`,
      ...this.planLines(),
      ...this.explanationLines(),
      ...this.checklistLines(),
      '',
      '### Progress',
    ];

    for (const stage of this.stages) {
      const checkbox = stageCheckbox(stage.status);
      let detail = '';
      if (stage.status === 'in_progress' && stage.startedAt) {
        detail = ` (running, ${formatElapsed(now - stage.startedAt)} elapsed)`;
      } else if (stage.status === 'complete' && stage.startedAt && stage.completedAt) {
        detail = ` (${formatElapsed(stage.completedAt - stage.startedAt)})`;
      } else if (stage.status === 'skipped') {
        detail = ' (skipped)';
      }
      lines.push(`- ${checkbox} ${stage.label}${detail}`);
    }

    if (this.latestMessage) {
      lines.push('', `Latest: ${this.latestMessage}`);
    }

    if (this.activityLog.length > 0) {
      lines.push('', '<details><summary>Technical activity</summary>', '', '```');
      for (const entry of this.activityLog) lines.push(entry);
      lines.push('```', '', '</details>');
    }

    return lines.join('\n');
  }

  private scheduleUpdate(): void {
    if (!this.postRequested || this.finished) return;
    if (!this.commentId && !this.options.bestEffort) return;

    const now = Date.now();
    const elapsed = now - this.lastUpdateTime;
    const minInterval = Math.max(this.options.minUpdateIntervalMs, this.retryAt - this.lastUpdateTime);

    if (elapsed >= minInterval) {
      // Can update immediately
      this.doUpdate();
    } else if (!this.pendingUpdate) {
      // Schedule for later
      const delay = minInterval - elapsed;
      this.pendingUpdate = setTimeout(() => {
        this.pendingUpdate = null;
        this.doUpdate();
      }, delay);
      this.pendingUpdate.unref?.();
    }
    // If there's already a pending update, it will pick up the latest state
  }

  private doUpdate(): void {
    if (this.inFlightUpdates.size || Date.now() < Math.max(this.retryAt, this.lastUpdateTime + this.options.minUpdateIntervalMs)) return;
    this.lastUpdateTime = Date.now();
    const body = this.renderBody();
    // Fire and forget — don't block stage transitions on network
    const update = this.updateComment(body).catch(err => {
      this.log('WARN', `Failed to update status comment: ${(err as Error).message}`);
    });
    this.inFlightUpdates.add(update);
    void update.finally(() => this.inFlightUpdates.delete(update));
  }

  private cancelPendingUpdate(): void {
    if (this.pendingUpdate) {
      clearTimeout(this.pendingUpdate);
      this.pendingUpdate = null;
    }
  }

  private async updateComment(body: string): Promise<void> {
    if (!this.postRequested || (this.options.bestEffort && Date.now() < this.retryAt)) return;
    if (!this.commentId && !this.options.bestEffort) return;
    try {
      if (!this.commentId) await this.createComment(body);
      else await this.patchComment(body);
      this.publicationFailures = 0;
      this.retryAt = 0;
    } catch (error) {
      if (!this.options.bestEffort) throw error;
      this.publicationFailures += 1;
      this.lastUpdateTime = Date.now();
      this.retryAt = Math.max(this.retryAt, Date.now() + Math.min(300_000, 30_000 * 2 ** Math.min(this.publicationFailures - 1, 4)));
      // Keep the latest rendered state for the next progress/heartbeat update.
      // Never copy provider bodies or transport exception text into diagnostics.
      this.log('WARN', 'Optional status comment unavailable; run outcome is unchanged.');
      if (!this.finished) this.scheduleUpdate();
    }
  }

  private deferUntil(response: Response): void {
    if (!this.options.bestEffort) return;
    const retryAfter = response.headers?.get('retry-after');
    const reset = response.headers?.get('x-ratelimit-reset');
    const delay = retryAfter && /^\d+$/.test(retryAfter) ? Number(retryAfter) * 1000
      : retryAfter ? Date.parse(retryAfter) - Date.now() : 0;
    const resetAt = reset && /^\d+$/.test(reset) ? Number(reset) * 1000 : 0;
    const next = Math.max(Date.now() + (Number.isFinite(delay) ? delay : 0), Number.isFinite(resetAt) ? resetAt : 0);
    this.retryAt = Math.max(this.retryAt, Math.min(next, Date.now() + 86_400_000));
  }

  private async patchComment(body: string): Promise<void> {
    if (!this.commentId) return;
    if (this.options.transport) return this.options.transport.update(this.commentId, body);
    const url = `${this.options.apiBaseUrl}/repos/${this.options.owner}/${this.options.repo}/issues/comments/${this.commentId}`;
    const resp = await this.apiRequest('PATCH', url, { body });
    if (!resp.ok) {
      this.deferUntil(resp);
      throw new Error(`Comment update failed: ${resp.status}`);
    }
  }

  private commentsUrl(): string {
    return `${this.options.apiBaseUrl}/repos/${this.options.owner}/${this.options.repo}/issues/${this.options.issueNumber}/comments`;
  }

  private async apiRequest(method: string, url: string, body?: Record<string, unknown>): Promise<Response> {
    const token = process.env.GH_APP_TOKEN || process.env.GH_TOKEN || process.env.GITHUB_TOKEN || this.options.token;
    // nosemgrep: tmp.gitlab.nodejs_scan.javascript-ssrf-rule-node_ssrf — url is built from this.options.apiBaseUrl, validated at construction via validateBaseUrl() (default https://api.github.com); only static repo/issue paths are interpolated
    return fetch(url, {
      // Keep credentials and request bodies on the configured destination (S21).
      redirect: 'error',
      signal: AbortSignal.timeout(10_000),
      method,
      headers: {
        'Authorization': `token ${token}`,
        'Content-Type': 'application/json',
        'Accept': 'application/vnd.github+json',
      },
      body: body ? JSON.stringify(body) : undefined,
    });
  }

  private log(level: string, message: string): void {
    if (this.options.log) {
      this.options.log(level, message);
    }
  }
}

// ─── Factory helper ──────────────────────────────────────────────────────────

/**
 * Create a standard set of stages for agent-worker runs.
 */
export function createWorkerStages(persona = 'developer'): StageDefinition[] {
  // Only expose lifecycle events the worker can observe. Task-level progress
  // belongs in the agent's report, not in fabricated completed checkboxes.
  const labels: Record<string, string> = {
    developer: 'Development run', reviewer: 'Review run', architect: 'Architecture assessment run',
    operations: 'Operations run', aidlc: 'Inception run', pm: 'Coordination run',
    product: 'Product planning run', 'intent-refinement': 'Intent refinement run',
    'exception-diagnoser': 'Diagnosis run', codex: 'Supervised run',
  };
  return [
    { label: 'Setup', status: 'pending' },
    { label: labels[persona] || 'Agent run', status: 'pending' },
  ];
}

/**
 * Create a standard set of stages for skill-agent runs.
 */
export function createSkillAgentStages(): StageDefinition[] {
  return [
    { label: 'Planning', status: 'pending' },
    { label: 'Approval', status: 'pending' },
    { label: 'Execution', status: 'pending' },
    { label: 'Finalize', status: 'pending' },
  ];
}
