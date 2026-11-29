import type { DevOpsResult } from './l5Services';
import { reviewExecution } from './devopsTaskExecution';

type Document = Record<string, unknown>;
export type CodeRiskResult = DevOpsResult & { native_execution_id?: string; code_review?: {
  contract: string; request: Document; recommended_action: string; verification: Document;
} };
const record = (value: unknown): value is Document => value !== null && typeof value === 'object' && !Array.isArray(value);
function equal(value: unknown, expected: unknown): boolean {
  if (value === expected) return true;
  if (Array.isArray(value) && Array.isArray(expected)) return value.length === expected.length && value.every((item, index) => equal(item, expected[index]));
  return record(value) && record(expected) && Object.keys(value).length === Object.keys(expected).length
    && Object.keys(value).every(key => Object.prototype.hasOwnProperty.call(expected, key) && equal(value[key], expected[key]));
}

/** The MR transport uses a task ID as its job reference; execution is separate.
 * This contract is deliberately distinct from an investigation or legacy release.
 */
export function matchesCodeRiskReport(selected: CodeRiskResult, current: CodeRiskResult, evidence: Document): boolean {
  const review = selected.code_review;
  if (!review || review.contract !== 'aws-code-risk-mr-v1' || !equal(review, current.code_review)
    || evidence.kind !== 'devops_code_risk_review' || evidence.rubric_version !== review.contract
    || !equal(evidence.review_request, review.request) || !equal(evidence.verification, review.verification)
    || review.verification.status !== 'unqualified' || evidence.recommended_action !== review.recommended_action) return false;
  const pins = review.request;
  if (pins.contract !== review.contract || !['github', 'gitlab'].includes(String(pins.provider))
    || !['static-analysis', 'verification-testing'].includes(String(pins.effective_depth))
    || pins.requested_depth !== pins.effective_depth || !Number.isSafeInteger(pins.change_number) || Number(pins.change_number) < 1
    || !['repository', 'hostname'].every(key => typeof pins[key] === 'string' && pins[key])
    || !['base_revision', 'head_revision', 'target_revision'].every(key => typeof pins[key] === 'string' && /^[a-f0-9]{40}$/.test(pins[key]))) return false;
  const task = evidence.task;
  if (!record(task) || typeof task.agentSpaceId !== 'string' || !task.agentSpaceId || task.status !== 'COMPLETED'
    || task.taskType !== 'RELEASE_READINESS_REVIEW' || !selected.native_task_id || task.taskId !== selected.native_task_id
    || task.taskId !== selected.native_job_ref.record_id || task.taskId !== selected.native_job_ref.record_revision
    || !selected.native_execution_id || reviewExecution(task, evidence.execution_lookup) !== selected.native_execution_id
    || current.native_execution_id !== selected.native_execution_id || evidence.native_execution_id !== selected.native_execution_id) return false;
  const report = evidence.native_report;
  if (!record(report) || typeof report.record_id !== 'string' || !report.record_id
    || typeof report.sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(report.sha256) || !record(report.report)
    || report.report.recommendedAction !== review.recommended_action || !Array.isArray(report.report.risks)
    || !Array.isArray(evidence.journal_records)) return false;
  return evidence.journal_records.some(item => {
    if (!record(item) || item.recordId !== report.record_id || item.recordType !== 'release_analysis_report'
      || item.agentSpaceId !== task.agentSpaceId || item.executionId !== selected.native_execution_id) return false;
    let content = item.content;
    if (typeof content === 'string') {
      try { content = JSON.parse(content); } catch { return false; }
    }
    return record(content) && content.type === 'release_analysis_report' && equal(content.report, report.report);
  });
}
