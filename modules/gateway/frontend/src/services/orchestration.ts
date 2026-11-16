/**
 * Orchestration read API client (issue #4212).
 *
 * **Path prefix.** The route is `/orchestration/...`, NOT `/api/orchestration/...`.
 * `apiClient` prepends `VITE_API_URL` (`/api` in every deployed environment), and
 * CloudFront's `strip-api-prefix` viewer function removes that leading `/api`
 * before the request reaches the ALB — so the backend router mounts at
 * `/orchestration`. Spelling `/api` here produces `/api/api/orchestration`, which
 * misses the SPA fallback and returns HTML with a 200 (issue #4330).
 */

import { apiClient, buildQueryString } from './api';
import type {
  FlowExecution,
  FlowActivity,
  FlowExecutionParams,
  FlowGraph,
  FlowList,
  FlowListParams,
  GateDecisionResult,
  ResumeResult,
  AmendmentAcceptance,
  AmendmentDraft,
  AmendmentImpact,
  AmendmentProposalResult,
  RepositoryConnection,
} from '@/types/orchestration';

export interface IntakeAcceptance {
  session_id: string;
  task_id: string;
  retry_token: string;
  enqueued_at: number;
  thread_id: string;
}

export interface IntakeSession {
  session_id: string;
  working: boolean;
  awaiting_answer: boolean;
  open_questions: string[];
  draft_available: boolean;
  draft: Record<string, unknown>;
  issue_ref: string;
  last_response: string;
  repository: string;
  repository_connection?: RepositoryConnection | null;
  requested_issue: string;
  product_id: string;
  project_id?: string | null;
}

export interface DerivedIntakePlan {
  session_id: string;
  prerequisites: string[];
  proposal: Record<string, unknown>;
  wrote_nothing: boolean;
}

export interface IntakeStartRequest {
  product_id: string;
  project_id?: string | null;
  repository: string;
  repository_connection?: RepositoryConnection | null;
  issue: string;
  message: string;
  retry_token: string;
}

export interface GitlabPlanningRepository {
  repository: string;
  project_id: string;
  repository_connection: Extract<RepositoryConnection, { provider: 'gitlab' }>;
}

export const listGitlabPlanningRepositories = (productId: string, projectId?: string) =>
  apiClient.get<GitlabPlanningRepository[]>(`/orchestration/intake/gitlab-repositories?product_id=${encodeURIComponent(productId)}${projectId ? `&project_id=${encodeURIComponent(projectId)}` : ''}`);

export const startFlowIntake = (input: IntakeStartRequest) =>
  apiClient.post<IntakeAcceptance>('/orchestration/intake/sessions', input);

export const getIntakeSession = (sessionId: string) =>
  apiClient.get<IntakeSession>(`/orchestration/intake/sessions/${encodeURIComponent(sessionId)}`);

export const sendIntakeTurn = (sessionId: string, input: { message: string; retry_token: string }) =>
  apiClient.post<IntakeAcceptance>(`/orchestration/intake/sessions/${encodeURIComponent(sessionId)}/turns`, input);

export const deriveIntakePlan = (sessionId: string) =>
  apiClient.post<DerivedIntakePlan>(`/orchestration/intake/sessions/${encodeURIComponent(sessionId)}/plan`, {});

const amendmentBase = (flowId: string) =>
  `/orchestration/flows/${encodeURIComponent(flowId)}/amendments`;

export async function listAmendments(flowId: string): Promise<AmendmentDraft[]> {
  return apiClient.get<AmendmentDraft[]>(`${amendmentBase(flowId)}/drafts`);
}

export async function getAmendment(flowId: string, draftId: string): Promise<AmendmentDraft> {
  return apiClient.get<AmendmentDraft>(`${amendmentBase(flowId)}/drafts/${encodeURIComponent(draftId)}`);
}

export async function previewAmendment(flowId: string, draftId: string): Promise<AmendmentImpact> {
  return apiClient.post<AmendmentImpact>(`${amendmentBase(flowId)}/drafts/${encodeURIComponent(draftId)}/preview`, {});
}

export async function proposeAmendment(flowId: string, body: Record<string, unknown>): Promise<AmendmentProposalResult> {
  return apiClient.post<AmendmentProposalResult>(`${amendmentBase(flowId)}/proposals`, body);
}

export async function editAmendment(flowId: string, draftId: string, proposal: Record<string, unknown>, reason?: string) {
  return apiClient.post<AmendmentProposalResult>(`${amendmentBase(flowId)}/drafts/${encodeURIComponent(draftId)}/edit`, {
    proposal,
    reason: reason ?? null,
  });
}

export async function rejectAmendment(flowId: string, draftId: string, reason?: string): Promise<AmendmentDraft> {
  return apiClient.post<AmendmentDraft>(`${amendmentBase(flowId)}/drafts/${encodeURIComponent(draftId)}/reject`, { reason: reason ?? null });
}

export async function acceptAmendment(
  flowId: string,
  draft: Pick<AmendmentDraft, 'draft_id' | 'proposal_hash' | 'base_plan_version' | 'base_plan_hash'>,
  reason?: string
): Promise<AmendmentAcceptance> {
  return apiClient.post<AmendmentAcceptance>(`${amendmentBase(flowId)}/drafts/${encodeURIComponent(draft.draft_id)}/accept`, {
    expected_proposal_hash: draft.proposal_hash,
    expected_base_plan_version: draft.base_plan_version,
    expected_base_plan_hash: draft.base_plan_hash,
    reason: reason ?? null,
  });
}

/**
 * Fetch a whole flow for the graph view: every node including ones that have
 * never run, every edge, and per-node plus rolled-up cost.
 *
 * A `flow_id` belonging to another org returns 404, not 403 — a 403 would confirm
 * the id exists somewhere and let a caller enumerate flows by status code.
 */
export async function getFlowGraph(flowId: string, signal?: AbortSignal): Promise<FlowGraph> {
  return apiClient.get<FlowGraph>(`/orchestration/flows/${encodeURIComponent(flowId)}?include_activity=false`, signal);
}

export async function getFlowActivity(flowId: string, nodeIds: string[], signal?: AbortSignal): Promise<FlowActivity> {
  const params = new URLSearchParams();
  nodeIds.forEach((nodeId) => params.append('node_ids', nodeId));
  return apiClient.get<FlowActivity>(`/orchestration/flows/${encodeURIComponent(flowId)}/activity?${params}`, signal, true);
}

/**
 * Approve a gate: `awaiting_gate -> passed` (issue #4213, AC-5).
 *
 * The body carries an optional reason and the reviewed revision hash. It deliberately cannot carry
 * `actor_kind` — attribution is derived server-side from the authenticated
 * session, and the request model forbids extra fields, so a body asserting
 * `actor_kind` is a 422 rather than a silently-honoured claim.
 */
export async function approveGate(gateId: string, reason?: string, expectedPlanHash?: string, executionPreview?: GateExecutionPreview): Promise<GateDecisionResult> {
  return apiClient.post<GateDecisionResult>(
    `/orchestration/gates/${encodeURIComponent(gateId)}/approve`,
    { reason: reason ?? null, ...(expectedPlanHash ? { expected_plan_hash: expectedPlanHash } : {}), ...(executionPreview ? { execution_preview: { snapshot: executionPreview.snapshot, window_request: executionPreview.window_request, evidence_id: executionPreview.evidence_id } } : {}) }
  );
}

/** Reject a gate: `awaiting_gate -> rejected_at_gate` (AC-6). */
export async function rejectGate(gateId: string, reason?: string, expectedPlanHash?: string): Promise<GateDecisionResult> {
  return apiClient.post<GateDecisionResult>(
    `/orchestration/gates/${encodeURIComponent(gateId)}/reject`,
    { reason: reason ?? null, ...(expectedPlanHash ? { expected_plan_hash: expectedPlanHash } : {}) }
  );
}

export interface GateExecutionPreview {
  product?: { required: boolean; product_id: string | null; project_id?: string | null; can_bind_draft: boolean; ready: boolean; problem: string | null };
  required: boolean;
  ready: boolean;
  snapshot?: string;
  evidence_id?: string | null;
  evidence?: Record<string, unknown> | null;
  problems: string[];
  window_request?: Record<string, unknown> | null;
  runs: { node_id: string; title: string; workflow: string; target: { account_id: string; region: string; resource_id: string }; acceptance: string; criteria: string[] }[];
}

export interface GatePlanPreview {
  execution?: GateExecutionPreview;
  version: number;
  plan_hash: string;
  superseded_at: string | null;
  plan_document: {
    title: string;
    nodes: { address: string; title: string; kind: string }[];
    proposed_execution_policy?: Record<string, unknown>;
    execution_policy?: Record<string, unknown>;
    [key: string]: unknown;
  };
}

export async function bindDraftProduct(flowId: string, productId: string, plan: GatePlanPreview, projectId?: string): Promise<void> {
  await apiClient.post(`/orchestration/flows/${encodeURIComponent(flowId)}/draft/product`, {
    product_id: productId,
    ...(projectId ? { project_id: projectId } : {}),
    expected_plan_version: plan.version,
    expected_plan_hash: plan.plan_hash,
  });
}

export async function getGatePlanPreview(flowId: string, gateId?: string): Promise<GatePlanPreview> {
  const plans = await apiClient.get<GatePlanPreview[]>(`/orchestration/flows/${encodeURIComponent(flowId)}/plans`);
  const current = Array.isArray(plans) ? plans.filter(plan => plan?.superseded_at === null) : [];
  if (current.length !== 1 || !/^[a-f0-9]{64}$/.test(current[0].plan_hash)
      || !Array.isArray(current[0].plan_document?.nodes)
      || !current[0].plan_document.nodes.every(node => node && typeof node.address === 'string'
        && typeof node.title === 'string' && typeof node.kind === 'string')) {
    throw new Error('The current plan revision could not be verified. Reload its preview before deciding.');
  }
  return gateId ? { ...current[0], execution: await apiClient.get<GateExecutionPreview>(`/orchestration/gates/${encodeURIComponent(gateId)}/execution-preview`) } : current[0];
}

/** #9691: the revision-bound review recovery the dashboard's unblock option drives. */
export interface ReviewRecoveryRequest {
  expected_attempt: number;
  expected_plan_version: number;
  expected_run_id: string;
  expected_head_sha: string;
  reason: string;
  expected_snapshot?: string;
}
export interface ReviewRecoveryPreview {
  snapshot: string;
  next_action?: string;
  attempts_preserved?: boolean;
  receipts_preserved?: boolean;
  accepted?: boolean;
  created?: boolean;
  decision_id?: string;
}

export async function previewReviewRecovery(nodeId: string, body: ReviewRecoveryRequest): Promise<ReviewRecoveryPreview> {
  return apiClient.post<ReviewRecoveryPreview>(`/orchestration/nodes/${encodeURIComponent(nodeId)}/review-recovery/preview`, body);
}

export async function acceptReviewRecovery(nodeId: string, body: ReviewRecoveryRequest): Promise<ReviewRecoveryPreview> {
  return apiClient.post<ReviewRecoveryPreview>(`/orchestration/nodes/${encodeURIComponent(nodeId)}/review-recovery/accept`, body);
}

/** The flow's current (non-superseded) accepted plan version, or null when it cannot be read. */
export async function getCurrentPlanVersion(flowId: string): Promise<number | null> {
  const plans = await apiClient.get<Array<{ version?: number; superseded_at?: string | null }>>(`/orchestration/flows/${encodeURIComponent(flowId)}/plans`);
  const current = Array.isArray(plans) ? plans.filter(plan => plan?.superseded_at === null) : [];
  return current.length === 1 && typeof current[0].version === 'number' ? current[0].version : null;
}

/**
 * Resume a stalled (`failed`) or halted node back to `ready` (AC-9).
 *
 * Both edges are human-only in the engine's transition table. Resuming does not
 * increment `attempts`: the cycle bound is spent when the node actually runs, and
 * charging it here would immediately re-halt a node resumed from `halted`.
 */
export async function resumeNode(nodeId: string, reason?: string): Promise<ResumeResult> {
  return apiClient.post<ResumeResult>(
    `/orchestration/nodes/${encodeURIComponent(nodeId)}/resume`,
    { reason: reason ?? null }
  );
}

/**
 * List the caller's org's delivery flows (issue #4869).
 *
 * The entry point the engine had none of: the graph view is addressable only by
 * flow id, so before this a flow nobody had the id for was invisible along with
 * every gate waiting on a human.
 *
 * **Filtering and paging happen server-side, and that is load-bearing.** The
 * status and needs-me predicates are derived from node and decision aggregates,
 * so a client cannot compute them from a page it already holds — and filtering a
 * page client-side would show "3 flows need you" out of the 25 that happened to
 * be fetched, which is a lie about the rest of the list.
 *
 * `limit` over 100 is a 422 rather than a silent clamp, so a caller cannot
 * believe it received 500 rows and page as though it had.
 */
export async function listFlows(params: FlowListParams = {}, signal?: AbortSignal): Promise<FlowList> {
  // `buildQueryString` drops undefined/null/'' — so an unset filter is absent
  // from the URL rather than sent as an empty value the route would 422 on
  // (`status=` is not a member of the enum).
  const query = buildQueryString({
    product_id: params.product_id,
    project_id: params.project_id,
    limit: params.limit,
    offset: params.offset,
    q: params.q,
    status: params.status,
    // Sent only when true: `needs_me=false` is the default server-side, and
    // omitting it keeps the shared-link URL to the filters actually applied.
    needs_me: params.needs_me ? true : undefined,
    include_archived: params.include_archived ? true : undefined,
    sort: params.sort,
  });
  const result = await apiClient.get<FlowList>(`/orchestration/flows${query}`, signal);
  // UI and API releases roll out independently. Older servers ignore unknown
  // query parameters; never display their tenant-wide list inside a Product.
  if ((params.product_id && result.product_id !== params.product_id) || (params.project_id && result.project_id !== params.project_id)) {
    throw new Error('The server could not confirm this product’s delivery flows. Please retry shortly.');
  }
  return result;
}

/**
 * Fetch execution progress and blocks for one flow (issue #5145).
 *
 * The read side of the delivery ledger: per node and cycle, the phase, whether it
 * is moving, the next scheduled check, and — when stopped — the typed block naming
 * who acts and what they supply.
 *
 * **Read-only by construction.** There is no mutating verb on this path;
 * approving a gate or resuming a node still goes through `approveGate` /
 * `resumeNode` above. The payload also carries no claim binding: the server
 * withholds `claim_id`/`claim_generation` deliberately, so nothing here can be
 * replayed as authority.
 *
 * Paged, because a long-running flow's history is unbounded. `total` reports the
 * flow's whole count so a caller showing one page can say what it is not showing,
 * and `limit` above the server ceiling is a 422 rather than a silent clamp.
 *
 * A `flow_id` belonging to another org returns the same 404 as an unknown one.
 *
 * `signal` is threaded through so a caller can abort in flight. That is not a
 * nicety on a polling read: without it, unmounting the flow page leaves requests
 * running against a screen nobody is looking at, and a response landing after
 * navigation resolves into a component that is gone.
 */
export async function getFlowExecution(
  flowId: string,
  params: FlowExecutionParams = {},
  signal?: AbortSignal
): Promise<FlowExecution> {
  const query = buildQueryString({ limit: params.limit, offset: params.offset });
  return apiClient.get<FlowExecution>(
    `/orchestration/flows/${encodeURIComponent(flowId)}/execution${query}`,
    signal
  );
}


export async function getFlowTimeline(flowId: string, offset = 0, signal?: AbortSignal): Promise<import('@/types/orchestration').FlowTimeline> {
  return apiClient.get(`/orchestration/flows/${encodeURIComponent(flowId)}/timeline${buildQueryString({ limit: 100, offset })}`, signal);
}
