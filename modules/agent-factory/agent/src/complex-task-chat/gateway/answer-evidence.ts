/**
 * Source coverage a turn reports for its answer (#8113).
 *
 * Mirrors the gateway's `AnswerEvidence` (src/agentauth/chat_answer_evidence.py) and the
 * frontend parser (hooks/useAgUiEvents.ts `parseAnswerEvidence`), bound for bound: it is
 * sent with the final model invocation (the delivery relay attaches it to the streamed
 * assistant message as the AG-UI `answer_evidence` event) and recorded on the turn result.
 */
import { z } from 'zod';

const instant = z.string().max(64).regex(/^\d{4}-\d{2}-\d{2}T[0-9:.]+(?:Z|[+-]\d{2}:\d{2})$/);
export const coverageStatus = z.enum(['available', 'empty', 'denied', 'unavailable', 'partial']);
export const evidenceCoverage = z.object({
  source: z.string().min(1).max(100),
  status: coverageStatus,
  reason: z.string().min(1).max(160).optional(),
}).strict();
export const evidenceSource = z.object({
  label: z.string().min(1).max(100),
  url: z.string().min(1).max(2048).refine(value => value.startsWith('https://') || (value.startsWith('/') && !value.startsWith('//'))),
}).strict();
const reference = z.object({
  ref: z.string().min(1).max(2048).optional(),
  version_id: z.string().min(1).max(2048).optional(),
  url: z.string().max(2048).optional(),
}).passthrough().refine(value => !!(value.ref || value.version_id));
export const productAnswerSchema = z.object({
  architecture_view: z.object({ product_id: z.string().regex(/^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/),
    source_ids: z.array(z.string().min(1).max(128)).max(50).default([]) }).strict().nullable().optional(),
  sections: z.array(z.object({ claims: z.array(z.object({
    text: z.string().min(1).max(16_000), citation_id: z.string().regex(/^[a-f0-9]{64}$/),
    source_id: z.string().min(1).max(128), kind: z.string().min(1).max(128),
    native_revision: z.string().min(1).max(128), analyzed_revision: z.string().min(1).max(128),
    evidence: z.array(reference).min(1).max(50),
    // Match ProductClaim on the Gateway before comparing the durable result receipt.
    corrections: z.array(z.object({
      revision: z.number().int().nonnegative(), effective: z.json(), conflicting_inference: z.boolean(),
    }).passthrough()).max(20).default([]),
  }).passthrough()).max(50) }).passthrough()).length(1),
  coverage: z.object({
    status: z.enum(['complete', 'partial']), missing_sources: z.array(z.string().max(128)).max(50).default([]),
    unavailable_services: z.array(z.string().max(128)).max(50).default([]),
  }).passthrough(),
  mixed_revisions: z.array(z.object({
    source_id: z.string().max(128), revisions: z.array(z.string().max(128)).max(50),
  }).passthrough()).max(50).default([]),
  truncation: z.object({ truncated: z.boolean() }).passthrough(),
}).passthrough();
export const answerEvidenceSchema = z.object({
  status: z.enum(['ok', 'empty', 'denied', 'unavailable', 'partial']),
  from: instant.optional(),
  to: instant.optional(),
  timezone: z.string().min(1).max(64).optional(),
  observed_at: instant.optional(),
  coverage: z.array(evidenceCoverage).max(32).default([]),
  sources: z.array(evidenceSource).max(32).default([]),
  has_more: z.boolean().default(false),
  product_answer: productAnswerSchema.optional(),
}).strict();

export type AnswerEvidence = z.infer<typeof answerEvidenceSchema>;
export type EvidenceCoverage = z.infer<typeof evidenceCoverage>;
export type EvidenceSource = z.infer<typeof evidenceSource>;
export type ProductAnswer = z.infer<typeof productAnswerSchema>;
