import { z } from "zod";
import { capabilitySchema, personaSchema, verifySnapshot, sha256 } from "./persona.js";
import { HARNESS_CONTRACT_REVISION, type VerifiedRunPolicy } from "./admission.js";

const digest = z.string().regex(/^[a-f0-9]{64}$/);
const capabilities = z.array(capabilitySchema).max(32);
export const taskRuntimeToolSchema = z.strictObject({
  permission: z.string().regex(/^[a-z][a-z0-9_]{0,47}\.[a-z][a-z0-9_]{0,63}$/), capability: capabilitySchema,
  definition: z.strictObject({ type: z.literal("function"), name: z.string(), description: z.string().min(1).max(2000),
    parameters: z.record(z.string(), z.unknown()), strict: z.literal(false) }),
});
const harnessSchema = z.strictObject({
  model_input_transport: z.strictObject({ version: z.literal(1), max_request_bytes: z.literal(1048576), chunk_bytes: z.literal(32768) }).optional(),
  traceparent: z.string().regex(/^00-(?!0{32}-)[a-f0-9]{32}-(?!0{16}-)[a-f0-9]{16}-0[01]$/).optional(),
  tools: z.array(taskRuntimeToolSchema).min(1).max(64).optional(),
  snapshot: z.strictObject({ definition: z.string().max(65536), digest, instructions: z.string().max(262144), skillSources: z.string().max(2097152) }),
  policy: z.strictObject({
    personaKey: z.string(), personaDigest: digest, compatibilityClass: z.literal("codex-sdk"),
    harnessRevision: z.literal(HARNESS_CONTRACT_REVISION), canonicalModel: z.string().min(1).max(128),
    allowedEfforts: z.array(z.enum(["low", "medium", "high", "xhigh"])).min(1).max(4),
    capabilityLayers: z.strictObject({ tenant: capabilities, principal: capabilities, run: capabilities, surface: capabilities, runtime: capabilities }),
    limits: personaSchema.shape.limits, deadlineMs: z.number().int().positive().safe(),
  }),
});

/** Validate trusted-host bootstrap metadata, never derive authority from task text.
 * Gateway admission must freeze these fields before this entrypoint is registered.
 */
export function taskHarness(start: {
  harness: unknown; persona: string; deadline_at: string; repository?: unknown;
  model_binding: { model_id: string; transport: string; invocability_verified: boolean };
  limits: { max_turns: number; max_output_tokens_per_turn: number };
}) {
  const parsed = harnessSchema.parse(start.harness);
  const snapshot = verifySnapshot(parsed.snapshot);
  const policy: VerifiedRunPolicy = parsed.policy;
  if (start.persona !== `agent-task-${policy.personaKey}` || start.model_binding.transport !== "openai_responses"
    || start.model_binding.invocability_verified !== true || start.model_binding.model_id !== policy.canonicalModel
    || policy.personaDigest !== snapshot.digest || !Number.isFinite(Date.parse(start.deadline_at))
    || policy.deadlineMs > Date.parse(start.deadline_at)
    || policy.limits.maxTurns > start.limits.max_turns) throw new Error("Task harness bootstrap binding mismatch");
  const tools = parsed.tools ?? [];
  if (new Set(tools.map(tool => tool.permission)).size !== tools.length
    || tools.some(tool => tool.definition.name !== taskToolName(tool.permission)
      || Object.values(policy.capabilityLayers).some(layer => !layer.includes(tool.capability)))) throw new Error("Task tool capability binding mismatch");
  const repository = start.repository === undefined ? undefined : z.strictObject({
    binding: z.strictObject({ provider: z.enum(["github", "gitlab"]), repositoryId: z.string().regex(/^[1-9][0-9]*$/),
      sourceRevision: z.string().regex(/^[a-f0-9]{40}$/) }),
    capabilities: z.array(z.enum(["repository.read", "repository.write", "change.create"])).min(1).max(3),
  }).parse(start.repository);
  if (repository && (new Set(repository.capabilities).size !== repository.capabilities.length
    || repository.capabilities.some(capability => !tools.some(tool => tool.capability === capability)))) throw new Error("Task repository capability mismatch");
  return { snapshot, policy, tools, repository, modelInputTransport: parsed.model_input_transport };
}

interface Citation { ref: string; source: string; artifact_id?: string }
interface Report { findings: { evidence_refs: string[] }[]; evidence_refs: Citation[] }

export class TaskReportError extends Error {
  constructor(readonly code: "invalid_json" | "invalid_schema" | "unsupported_evidence" | "undeclared_evidence" | "execution_evidence_required") {
    super(`Task report ${code.replaceAll("_", " ")}`);
  }
}

/** Reuse the Task report schema, then require host-known citation identities.
 * Structural grounding does not certify the semantic truth of model findings.
 */
export function parseTaskReport(raw: string, evidence: ReadonlyMap<string, Citation>, assertReport: (value: unknown) => void, requireArtifactEvidence = false) {
  let report: unknown;
  try { report = JSON.parse(raw); } catch { throw new TaskReportError("invalid_json"); }
  try { assertReport(report); } catch { throw new TaskReportError("invalid_schema"); }
  const parsed = report as Report;
  const declared = new Set<string>();
  for (const citation of parsed.evidence_refs) {
    const actual = evidence.get(citation.ref);
    if (declared.has(citation.ref) || !actual || actual.source !== citation.source || actual.artifact_id !== citation.artifact_id) {
      throw new TaskReportError("unsupported_evidence");
    }
    declared.add(citation.ref);
  }
  if (parsed.findings.some(finding => finding.evidence_refs.some(ref => !declared.has(ref)))) throw new TaskReportError("undeclared_evidence");
  if (requireArtifactEvidence && parsed.findings.some(finding => !finding.evidence_refs.some(ref => evidence.get(ref)?.source === "artifact"))) {
    throw new TaskReportError("execution_evidence_required");
  }
  return report;
}


/** Stable Task v1 permission-to-function encoding; this does not grant authority.
 * Reviewed tool implementations still provide schemas, descriptions and routing. */
export function taskToolName(permission: string): string {
  if (!/^[a-z][a-z0-9_]{0,47}\.[a-z][a-z0-9_]{0,63}$/.test(permission)) throw new Error("Invalid Task tool permission");
  return `adp_${sha256(permission).slice(0, 56)}`;
}
