export type FixClass = "none" | "mechanical" | "author_required";

export interface ReviewFinding {
  id: string;
  title: string;
  impact: "critical" | "high" | "medium" | "low";
  confidence: "high" | "medium" | "low";
  blocking: boolean;
  fixClass: FixClass;
  details: string;
  file: string;
  line: number | null;
  recommendedFix: string;
}

export interface ReviewVerdict {
  verdict: "approve" | "request_changes";
  summary: string;
  findings: ReviewFinding[];
  /** Reporting only. Missing evidence does not establish a current-PR defect. */
  validationGaps: string[];
}

export function requiresChanges(verdict: ReviewVerdict): boolean {
  // The model's headline cannot create a hold without an actual blocker.
  return verdict.findings.some((finding) => finding.blocking);
}

interface CodexEnvelopeBase {
  version: "1.0";
  message_id: string;
  arrived_at: string;
  tenant_id: string;
  installation_id: number;
  repository: string;
  correlation?: {
    correlation_id?: string;
    root_human_id?: string;
    parent_invocation_id?: string | null;
  };
}

export interface CodexPullRequestReviewEnvelope extends CodexEnvelopeBase {
  kind: "codex_pr_review";
  pull_request: {
    number: number;
    issue_number: number;
    head_ref: string;
    base_ref: string;
    expected_head_sha: string;
    html_url: string;
    triggering_comment?: string;
    review_only?: { base_sha: string; merged: boolean; merge_sha: string | null };
  };
}

export interface CodexIssueReviewEnvelope extends CodexEnvelopeBase {
  kind: "codex_issue_review";
  issue: {
    number: number;
    triggering_comment: string;
  };
}

export interface CodexEngineReviewEnvelope extends CodexEnvelopeBase {
  kind: "codex_engine_review";
  issue_number: number;
  cycle: {
    action: "review" | "repair";
    repo: string;
    pr_number: number;
    head_sha: string;
    findings: unknown[];
    allow_story_repairs: boolean;
    accepted_scope?: string;
    reviewer_owned_delivery?: boolean;
    recovery?: { source: "existing_pr" | "checkpoint"; prior_run_id: string; checkpoint_sha: string };
  };
}

export type CodexReviewEnvelope =
  | CodexEngineReviewEnvelope
  | CodexPullRequestReviewEnvelope
  | CodexIssueReviewEnvelope;

const SHA_RE = /^[0-9a-f]{40}$/;
const REPO_RE = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const AGENT_BRANCH_RE = /^agent\/(?:codex-)?issue-(\d+)(?:-[A-Za-z0-9._-]+)?$/;

export function issueFromAgentBranch(branch: string): number | null {
  const match = AGENT_BRANCH_RE.exec(branch);
  if (!match?.[1]) return null;
  const issue = Number(match[1]);
  return Number.isSafeInteger(issue) && issue > 0 ? issue : null;
}

function requiredString(value: unknown, name: string): string {
  if (typeof value !== "string" || value.trim() === "") {
    throw new Error(`${name} must be a non-empty string`);
  }
  return value;
}

function requiredPositiveInteger(value: unknown, name: string): number {
  if (!Number.isSafeInteger(value) || (value as number) <= 0) {
    throw new Error(`${name} must be a positive integer`);
  }
  return value as number;
}

export function parseEnvelope(raw: string): CodexReviewEnvelope {
  const value = JSON.parse(raw) as Record<string, unknown>;
  if (value.version !== "1.0" || value.persona !== "agent-codex-reviewer") {
    throw new Error("unsupported codex reviewer envelope");
  }
  const payload = value.payload as Record<string, unknown> | undefined;
  const sourceRef = value.source_ref as Record<string, unknown> | undefined;
  const repository = requiredString(sourceRef?.repo, "repository");
  const gitlab = payload?.provider === "gitlab" && (value.channel === "gitlab"
    || value.channel === "orchestration" && sourceRef?.provider === "gitlab");
  if (!(gitlab ? /^[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)+$/ : REPO_RE).test(repository)
      || repository.split("/").some(part => part === "." || part === "..")) throw new Error("repository is invalid");
  const common = {
    version: "1.0" as const,
    message_id: requiredString(value.message_id, "message_id"),
    arrived_at: requiredString(value.arrived_at, "arrived_at"),
    tenant_id: requiredString(value.tenant_id, "tenant_id"),
    installation_id: gitlab ? 0 : requiredPositiveInteger(
      sourceRef?.installation_id,
      "installation_id",
    ),
    repository,
    correlation:
      typeof value.correlation === "object" && value.correlation !== null
        ? (value.correlation as CodexReviewEnvelope["correlation"])
        : undefined,
  };
  if (gitlab && value.review_cycle_input === undefined) {
    const bound = value.gitlab_review as Record<string, unknown> | undefined;
    if (!bound) return { ...common, kind: "codex_issue_review", issue: { number: requiredPositiveInteger(sourceRef?.issue, "issue.number"), triggering_comment: requiredString((payload?.content as Record<string, unknown>)?.body, "review request") } };
    const number = requiredPositiveInteger(bound.number, "merge request");
    const branch = requiredString(bound.head_ref, "MR head branch");
    const issue = issueFromAgentBranch(branch);
    if (sourceRef?.pr !== number || sourceRef?.issue !== number || !SHA_RE.test(String(bound.expected_head_sha))) throw new Error("GitLab MR binding invalid");
    const reviewOnly = bound.review_only as Record<string, unknown> | undefined;
    if ((!issue && !reviewOnly) || (reviewOnly && (!SHA_RE.test(String(reviewOnly.base_sha)) || reviewOnly.merged !== false || reviewOnly.merge_sha !== null))) throw new Error("GitLab read-only binding invalid");
    return { ...common, kind: "codex_pr_review", pull_request: { number, issue_number: issue ?? number,
      ...(reviewOnly ? { review_only: { base_sha: String(reviewOnly.base_sha), merged: false, merge_sha: null } } : {}), head_ref: branch, base_ref: requiredString(bound.base_ref, "MR base branch"), expected_head_sha: String(bound.expected_head_sha), html_url: requiredString(bound.html_url, "MR URL"), triggering_comment: String((payload?.content as Record<string, unknown>)?.body ?? "") } };
  }
  if (value.review_cycle_input !== undefined) {
    const cycle = value.review_cycle_input as Record<string, unknown>;
    const intent = value.intent as Record<string, unknown> | undefined;
    if (!cycle || intent?.trigger !== "engine_review_cycle"
        || !["review", "repair"].includes(String(cycle.action))
        || cycle.repo !== repository || !SHA_RE.test(String(cycle.head_sha))
        || !Array.isArray(cycle.findings) || !cycle.operation_key || typeof cycle.accepted_scope !== "string" || !cycle.accepted_scope
        || Buffer.byteLength(JSON.stringify(cycle), "utf8") > 32768) {
      throw new Error("invalid engine review-cycle input");
    }
    const recovery = cycle.recovery as CodexEngineReviewEnvelope["cycle"]["recovery"];
    if (recovery != null && (!["existing_pr", "checkpoint"].includes(recovery.source)
        || typeof recovery.prior_run_id !== "string" || !recovery.prior_run_id
        || recovery.checkpoint_sha !== cycle.head_sha)) {
      throw new Error("invalid stalled-story recovery input");
    }
    return {
      ...common,
      kind: "codex_engine_review",
      issue_number: requiredPositiveInteger(sourceRef?.issue, "issue.number"),
      cycle: {
        action: cycle.action as "review" | "repair",
        repo: repository,
        pr_number: requiredPositiveInteger(cycle.pr_number, "pull_request.number"),
        head_sha: cycle.head_sha as string,
        findings: cycle.findings,
        allow_story_repairs: cycle.allow_story_repairs === true,
        accepted_scope: cycle.accepted_scope,
        reviewer_owned_delivery: cycle.reviewer_owned_delivery === true,
        ...(recovery ? { recovery } : {}),
      },
    };
  }
  if (!payload) throw new Error("payload is required");
  const pr = payload?.pull_request as Record<string, unknown> | undefined;
  if (!pr) {
    const issue = payload.issue as Record<string, unknown> | undefined;
    const comment = payload.comment as Record<string, unknown> | undefined;
    const issueNumber = requiredPositiveInteger(sourceRef?.issue, "issue.number");
    const payloadIssueNumber = requiredPositiveInteger(
      issue?.number,
      "payload.issue.number",
    );
    if (issueNumber !== payloadIssueNumber) {
      throw new Error("source_ref.issue does not match payload.issue.number");
    }
    return {
      ...common,
      kind: "codex_issue_review",
      issue: {
        number: issueNumber,
        triggering_comment: requiredString(
          comment?.body,
          "issue.triggering_comment",
        ),
      },
    };
  }

  const head = pr.head as Record<string, unknown> | undefined;
  const base = pr.base as Record<string, unknown> | undefined;
  const comment = payload.comment as Record<string, unknown> | undefined;
  const headRef = requiredString(
    head?.ref,
    "pull_request.head_ref",
  );
  const branchIssue = issueFromAgentBranch(headRef);
  const readOnly = payload.review_only === true;
  if (branchIssue === null && !readOnly) throw new Error("pull_request head is not an agent issue branch");
  const expectedSha = requiredString(
    head?.sha,
    "pull_request.expected_head_sha",
  );
  if (!SHA_RE.test(expectedSha)) throw new Error("expected_head_sha is invalid");
  if (readOnly) {
    const sender = payload.sender as Record<string, unknown> | undefined;
    const author = comment?.user as Record<string, unknown> | undefined;
    const correlation = value.correlation as Record<string, unknown> | undefined;
    const intent = value.intent as Record<string, unknown> | undefined;
    const issue = payload.issue as Record<string, unknown> | undefined;
    const merged = pr.state === "closed" && pr.merged === true;
    if (value.channel !== "github" || intent?.trigger !== "mentioned"
        || sender?.type !== "User" || author?.type !== "User"
        || !Number.isSafeInteger(sender?.id) || Number(sender?.id) <= 0 || sender?.id !== author?.id
        || correlation?.is_human_rooted !== true || !correlation?.root_human_id
        || typeof comment?.body !== "string" || !comment.body.trim()
        || sourceRef?.issue !== pr.number || sourceRef?.pr !== pr.number || issue?.number !== pr.number
        || sourceRef?.sha !== expectedSha || !SHA_RE.test(String(base?.sha))
        || (head?.repo as Record<string, unknown> | undefined)?.full_name !== repository
        || (base?.repo as Record<string, unknown> | undefined)?.full_name !== repository
        || (pr.state !== "open" && !merged) || (merged && !SHA_RE.test(String(pr.merge_commit_sha)))) {
      throw new Error("invalid human review-only PR context");
    }
  }

  return {
    ...common,
    kind: "codex_pr_review",
    pull_request: {
      number: requiredPositiveInteger(
        sourceRef?.pr,
        "pull_request.number",
      ),
      issue_number: branchIssue ?? requiredPositiveInteger(sourceRef?.issue, "issue.number"),
      head_ref: headRef,
      base_ref: requiredString(
        base?.ref,
        "pull_request.base_ref",
      ),
      expected_head_sha: expectedSha,
      html_url: requiredString(pr.html_url, "pull_request.html_url"),
      ...(readOnly ? { review_only: {
        base_sha: base!.sha as string, merged: pr.merged === true,
        merge_sha: pr.merged === true ? pr.merge_commit_sha as string : null,
      } } : {}),
      ...(typeof comment?.body === "string" && comment.body.trim()
        ? { triggering_comment: comment.body }
        : {}),
    },
  };
}

export const reviewOutputSchema = {
  type: "object",
  properties: {
    verdict: { type: "string", enum: ["approve", "request_changes"] },
    summary: { type: "string" },
    findings: {
      type: "array",
      items: {
        type: "object",
        properties: {
          id: { type: "string" },
          title: { type: "string" },
          impact: {
            type: "string",
            enum: ["critical", "high", "medium", "low"],
          },
          confidence: { type: "string", enum: ["high", "medium", "low"] },
          blocking: { type: "boolean" },
          fixClass: {
            type: "string",
            enum: ["none", "mechanical", "author_required"],
          },
          details: { type: "string" },
          file: { type: "string" },
          line: { type: ["integer", "null"] },
          recommendedFix: { type: "string" },
        },
        required: [
          "id",
          "title",
          "impact",
          "confidence",
          "blocking",
          "fixClass",
          "details",
          "file",
          "line",
          "recommendedFix",
        ],
        additionalProperties: false,
      },
    },
    validationGaps: { type: "array", items: { type: "string" },
      description: "Non-blocking evidence notes: unrun checks, historical evidence, deferred acceptance and other validation limits. Never claim these passed. Concrete current-PR defects belong in findings; required CI is enforced independently by the controller." },
  },
  required: ["verdict", "summary", "findings", "validationGaps"],
  additionalProperties: false,
} as const;

export function parseVerdict(raw: string): ReviewVerdict {
  const parsed = JSON.parse(raw) as ReviewVerdict;
  if (!parsed || !["approve", "request_changes"].includes(parsed.verdict)) {
    throw new Error("Codex returned an invalid verdict");
  }
  if (!Array.isArray(parsed.findings) || !Array.isArray(parsed.validationGaps)) {
    throw new Error("Codex returned an invalid findings shape");
  }
  parsed.verdict = requiresChanges(parsed) ? "request_changes" : "approve";
  return parsed;
}
