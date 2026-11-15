import type { InvocationSource } from "./admission.js";

// TaskHost owns this receipt deadline, including asynchronous validation and
// publication. A cross-language contract test binds it to task_host.py.
export const TASK_HOST_TOOL_RECEIPT_MS = 180_000;
// Allow authority checks, receipt delivery and host cleanup around that budget.
// This is a transport allowance, never additional time to execute a host effect.
export const TASK_TOOL_TRANSPORT_MARGIN_MS = 30_000;

/** The MCP transport must outlive a permitted host operation. The caller's
 * overall admitted signal still bounds every request and stops in-flight work. */
export function sessionToolTimeoutMs(source: InvocationSource["kind"], remainingDurationMs: number): number {
  if (!Number.isSafeInteger(remainingDurationMs) || remainingDurationMs <= 0) throw new Error("Invalid tool deadline");
  return Math.min(remainingDurationMs, source === "task-api"
    ? TASK_HOST_TOOL_RECEIPT_MS + TASK_TOOL_TRANSPORT_MARGIN_MS : 120_000);
}
