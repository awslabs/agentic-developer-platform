/**
 * In-pod control state and the bounded command journal — Issue #3960.
 *
 * This module owns the answers to two questions the dashboard asks by polling:
 * "what phase is this run's control channel in?" and "what happened to the
 * command I submitted?" It is deliberately transport-free and SDK-free — no
 * `http`, no Claude SDK import — so that every rule below is unit-testable
 * without a socket or a model, and so a later story can wire real pause/abort
 * behaviour into it without touching request handling.
 *
 * Three properties are load-bearing:
 *
 * **Bounded memory.** A run lives up to six hours and a dashboard can submit
 * commands the whole time. An unbounded journal is a slow memory leak in a
 * long-lived pod, so terminal entries are capped and time-expired. Pending
 * entries are never evicted: dropping a pending command would make an
 * outstanding instruction look like it was never submitted, and the submitter
 * would reasonably retry it (revival-design §2).
 *
 * **Idempotency keyed by command id.** The same id with the same payload returns
 * the recorded outcome without reapplying — a network retry of one abort must not
 * become two aborts. The same id with *different* content is a conflict, not a
 * silent overwrite: two different intents sharing a key is a client bug, and
 * resolving it by guessing which one wins is how a steer gets replaced by an
 * abort nobody sent.
 *
 * **`unknown` is a real answer.** An expired id, an unrecognised id, or a
 * generation change all report `unknown`. They must never report `delivered`
 * (a lie about work reaching the model) and must never trigger a replay (the
 * previous generation may already have consumed the command). This is the same
 * discipline the gateway's liveness module applies to run status: loss of
 * contact is not evidence of what happened.
 */

/** The four verbs the channel routes. Verb-agnostic by construction (ADR-9). */
import { performance } from 'node:perf_hooks';
import {
  MAX_REVALIDATION_MS,
  type QueuedAuthorization,
  type ControlOrigin,
  type RevalidationOutcome,
} from './control-authorization';

export type ControlAction = 'pause' | 'resume' | 'steer' | 'abort';

/** The transient control phase of this run. Not an invocation terminal status. */
export type ControlPhase =
  | 'running'
  | 'pause_requested'
  | 'paused'
  | 'abort_requested'
  | 'terminal'
  | 'unavailable';

/**
 * The lifecycle of one submitted command.
 *
 * `delivered` means handed to the SDK at a real boundary — receipt, never
 * comprehension. The UI must not block on a model acknowledgement, so delivery
 * is deterministic and testable while the agent's pivot is best-effort.
 */
export type CommandStatus = 'pending' | 'delivered' | 'applied' | 'cancelled' | 'rejected' | 'unknown';

/** A journal entry as served in a state response. Carries no instruction text. */
export interface CommandRecord {
  command_id: string;
  action: ControlAction;
  status: CommandStatus;
  accepted_at: string | null;
  delivered_at: string | null;
  reason: string | null;
}

/** The state payload the gateway re-projects for the browser. */
export interface ControlStateSnapshot {
  generation: number;
  state: ControlPhase;
  capabilities: Record<ControlAction, boolean>;
  active_tool_count: number | null;
  updated_at: string;
  commands: CommandRecord[];
}

/** Outcome of submitting a command, mapped to an HTTP status by the listener. */
export type SubmitOutcome =
  | { kind: 'accepted'; record: CommandRecord }
  | { kind: 'replayed'; record: CommandRecord }
  | { kind: 'conflict' }
  | { kind: 'queue_full' }
  | { kind: 'unsupported' };

/**
 * Maximum live commands per pause/steer action (default 10 each). Pending,
 * delivered and executor work consume capacity until both journal and executor
 * settle. Resume and abort each have one independent slot, so a full steering
 * queue cannot block release or cancellation. Retries return their existing
 * outcome before capacity is checked; unique control floods remain bounded.
 */
export const DEFAULT_MAX_PENDING = 10;

/**
 * Maximum retained terminal entries (default 100) and their retention window
 * (default 30 minutes). Both bound the journal; whichever binds first wins. A
 * dashboard polls every 2 seconds while its modal is open, so 30 minutes is far
 * more than enough for a submitter to observe their own command's outcome, and an
 * outcome older than that is history rather than live state.
 */
export const DEFAULT_MAX_TERMINAL = 100;
export const DEFAULT_TERMINAL_RETENTION_MS = 30 * 60 * 1000;

/**
 * Statuses a command can be settled INTO. Excludes `pending` and `delivered`,
 * which is what stops `settle` being used to move an entry backwards into a
 * re-deliverable state.
 *
 * `unknown` belongs here, and its absence was a defect found by #3963's executor
 * coverage. Two paths already write it directly (`deliverAuthorized`'s handoff
 * throw, and `lookup` for an evicted id) and both set `settledAt`, so it was
 * already terminal in practice — but `settle('unknown')` returned false and
 * changed nothing. The abort path is where that mattered: an abort whose record
 * did not land calls `settle(commandId, 'unknown', ...)` to say so honestly, and
 * instead the command stayed `delivered` forever. That is the worst available
 * outcome for the operator — a stopped run whose journal still shows its abort
 * mid-flight — and it also leaked capacity, because a never-settled entry keeps
 * its `maxPending` slot and is never pruned.
 *
 * Adding it cannot resurrect a command: `unknown` is not `pending` or
 * `delivered`, so the backwards-move guard is unaffected.
 */
const TERMINAL_STATUSES: ReadonlySet<CommandStatus> = new Set<CommandStatus>([
  'applied',
  'cancelled',
  'rejected',
  'unknown',
]);

/** Internal entry: the record plus the payload fingerprint idempotency needs. */
interface JournalEntry {
  record: CommandRecord;
  /** Fingerprint of the submitted payload — what makes same-id/different-content detectable. */
  fingerprint: string;
  /** Epoch ms when the entry reached a terminal status; null while pending/delivered. */
  settledAt: number | null;
  authorization?: Readonly<QueuedAuthorization>;
  /**
   * The gateway's signed receipt for an accepted abort — Issue #3963.
   *
   * Set by {@link ControlStateStore.deliverAuthorized} from the live re-check's
   * response, and only when that check allowed the command. Held here rather than
   * on `record` for the same reason as `authorization`: `record` is projected to
   * the dashboard, and this is a bearer proof for this run's own finalizer.
   *
   * Distinct from `authorization.envelope`. The envelope is the operator's *request*
   * and is valid for its whole TTL whether or not the run ever took the command; the
   * receipt is the gateway's statement that it *accepted* this abort and recorded
   * durable intent first. Only the second one justifies deleting the queue message.
   */
  abortReceipt?: string;
  checking?: boolean;
  executing?: boolean;
}

export interface ControlStateOptions {
  /** Run generation. A token or state response from another generation is stale. */
  generation: number;
  /** Verbs this build can actually perform. Empty in S1 — every capability false. */
  supportedActions?: ReadonlySet<ControlAction>;
  /** Current runtime availability, intersected with the fixed implementation set. */
  capabilityProvider?: () => Record<ControlAction, boolean>;
  maxPending?: number;
  maxTerminal?: number;
  terminalRetentionMs?: number;
  /** Injected clock. Expiry must be testable without sleeping or touching a real run. */
  now?: () => number;
  /**
   * Live authority re-check immediately before a queued handoff.
   *
   * Returns {@link RevalidationOutcome} rather than a bare boolean so that an
   * `abort` decision can carry the gateway's signed acceptance receipt back with it
   * (#3963 review finding 1). The boolean form is still accepted — most tests inject
   * one, and it is the whole answer for every verb whose decision no later process
   * has to re-present.
   */
  revalidate?: (
    proof: Readonly<QueuedAuthorization>,
    generation: number,
  ) => Promise<RevalidationOutcome>;
}

/**
 * The run's control state and command journal.
 *
 * Single-instance per run. Every mutation goes through a method rather than
 * exposing the map, so the bounds and the idempotency rules cannot be bypassed
 * by a caller that reaches for the underlying structure.
 */
export class ControlStateStore {
  private readonly generation: number;
  private readonly supported: ReadonlySet<ControlAction>;
  private readonly capabilityProvider?: ControlStateOptions['capabilityProvider'];
  private readonly maxPending: number;
  private readonly maxTerminal: number;
  private readonly terminalRetentionMs: number;
  private readonly now: () => number;
  private readonly revalidate?: ControlStateOptions['revalidate'];

  /** Insertion-ordered, which is what makes FIFO delivery and eviction order free. */
  private readonly journal = new Map<string, JournalEntry>();
  private phase: ControlPhase = 'running';
  private activeToolCount: number | null = null;
  private updatedAt: number;

  constructor(options: ControlStateOptions) {
    this.generation = options.generation;
    this.supported = options.supportedActions ?? new Set<ControlAction>();
    this.capabilityProvider = options.capabilityProvider;
    this.maxPending = options.maxPending ?? DEFAULT_MAX_PENDING;
    this.maxTerminal = options.maxTerminal ?? DEFAULT_MAX_TERMINAL;
    this.terminalRetentionMs = options.terminalRetentionMs ?? DEFAULT_TERMINAL_RETENTION_MS;
    this.now = options.now ?? (() => Date.now());
    this.revalidate = options.revalidate;
    this.updatedAt = this.now();
  }

  /** Whether a verb is supported. S1 supports none, so this is always false. */
  isSupported(action: ControlAction): boolean {
    return this.supported.has(action);
  }

  /**
   * Capabilities as served in state.
   *
   * Intersects the fixed implementation allowlist with live adapter availability.
   * This projection never changes which verbs require signed authorization.
   */
  capabilities(): Record<ControlAction, boolean> {
    let available: Partial<Record<ControlAction, boolean>> | undefined;
    try { available = this.capabilityProvider?.(); }
    catch { available = {}; }
    const enabled = (action: ControlAction) => this.isSupported(action) &&
      (this.capabilityProvider === undefined || available?.[action] === true);
    return { pause: enabled('pause'), resume: enabled('resume'), steer: enabled('steer'), abort: enabled('abort') };
  }

  /**
   * Submit a command.
   *
   * Order of checks is the contract:
   * 1. unsupported verb — before any journal write, so a 501 leaves no trace of
   *    a command that was never going to run;
   * 2. known id — replay or conflict, before the queue cap, so a retry of an
   *    already-accepted command is not refused by a queue that is full *because
   *    of that same command*;
   * 3. queue cap — 429.
   */
  submit(action: ControlAction, commandId: string, fingerprint: string, authorization?: QueuedAuthorization): SubmitOutcome {
    if (!this.isSupported(action)) {
      return { kind: 'unsupported' };
    }

    this.prune();

    const existing = this.journal.get(commandId);
    if (existing) {
      if (existing.record.action !== action || existing.fingerprint !== fingerprint) {
        // Same key, different intent. Refusing is the only safe answer: applying
        // the new payload would silently discard the recorded outcome of the
        // first, and applying the old one would ignore what the caller asked for.
        return { kind: 'conflict' };
      }
      // Same key, same intent — a retry. Return what already happened without
      // reapplying, so a retried abort stays one abort.
      return { kind: 'replayed', record: { ...existing.record } };
    }

    // Keep the steering cap independent of a pending pause, and reserve bounded
    // escape slots so full queues cannot prevent resume or abort.
    const cap = action === 'resume' || action === 'abort' ? 1 : this.maxPending;
    if (this.liveCount(action) >= cap) {
      return { kind: 'queue_full' };
    }

    const record: CommandRecord = {
      command_id: commandId,
      action,
      status: 'pending',
      accepted_at: this.isoNow(),
      delivered_at: null,
      reason: null,
    };
    this.journal.set(commandId, { record, fingerprint, settledAt: null,
      authorization: authorization ? Object.freeze({ ...authorization }) : undefined });
    this.touch();
    return { kind: 'accepted', record: { ...record } };
  }

  /**
   * Look up a command's status.
   *
   * An id the journal has never seen — or one already evicted — is `unknown`
   * rather than absent. The distinction matters to the UI: `unknown` says "we
   * cannot tell you what happened", which is honest, whereas a 404 would invite
   * the client to resubmit a command that may already have been consumed.
   */
  lookup(commandId: string): CommandRecord {
    this.prune();
    const entry = this.journal.get(commandId);
    if (!entry) {
      return {
        command_id: commandId,
        action: 'pause',
        status: 'unknown',
        accepted_at: null,
        delivered_at: null,
        reason: 'command is not in this generation’s journal',
      };
    }
    return { ...entry.record };
  }

  /**
   * Mark a command handed to the SDK at a real boundary.
   *
   * Returns false for an unknown id rather than creating an entry: recording a
   * delivery for a command that was never accepted would invent a command.
   */
  markDelivered(commandId: string): boolean {
    const entry = this.journal.get(commandId);
    if (!entry || entry.authorization || entry.record.status !== 'pending') return false;
    entry.record.status = 'delivered';
    entry.record.delivered_at = this.isoNow();
    this.touch();
    return true;
  }

  /** Private attribution for a pending steer, copied from verified authorization. */
  steeringOrigin(commandId: string): ControlOrigin | null {
    const entry = this.journal.get(commandId);
    const proof = entry?.authorization;
    if (entry?.record.action !== 'steer' || entry.record.status !== 'pending' ||
        !proof?.principal || !['human_session', 'delegated_grant', 'flow_supervisor'].includes(proof.authorityKind ?? '')) return null;
    return { principal: proof.principal, authorityKind: proof.authorityKind! };
  }

  /**
   * The signed envelope that authorized a command, if it carried one — #3963.
   *
   * Exposed for exactly one caller: the abort path, which copies the proof into
   * the terminal record the supervising Python process reads. That process must
   * be able to tell an abort the gateway authorized from a file any code in this
   * pod could have written, and the envelope is the only artifact in the pod that
   * can make that distinction — it is signed with a key no worker holds.
   *
   * Returns the token only for a command still `delivered`, i.e. one actually in
   * flight. A settled command's proof has served its purpose, and handing it back
   * afterwards would let a later caller present a stale authorization.
   *
   * Deliberately *not* part of `CommandRecord`: that record is projected to the
   * dashboard, and the envelope is a bearer proof for this run's own listener.
   */
  authorizationProof(commandId: string): string | null {
    const entry = this.journal.get(commandId);
    if (!entry || !entry.authorization || entry.record.status !== 'delivered') return null;
    return entry.authorization.envelope;
  }

  /**
   * The exact request bytes the envelope was signed over, base64 — #3963.
   *
   * The companion to {@link authorizationProof}, and needed for the same reason by
   * the same single caller. The envelope commits to `sha256` of the operator's
   * request body, but the finalizing process never saw that body, so it held a
   * signed digest with no preimage to check it against. That left the *reason text*
   * — the one operator-authored string the platform quotes back as the human's
   * words — covered by no signature and readable from a file any code in this pod
   * can write.
   *
   * Returning the bytes lets the finalizer verify them against the signed digest
   * and take the reason from inside the signature instead of from beside it.
   *
   * Same `delivered`-only restriction as {@link authorizationProof}: these bytes
   * are half of a bearer proof, and handing them back after settlement would let a
   * later caller reconstruct an authorization that has already been used.
   *
   * Deliberately *not* part of `CommandRecord` — that record is projected to the
   * dashboard, and this is private journal material (see `QueuedAuthorization`,
   * "never exposed in status responses").
   */
  signedRequestBody(commandId: string): string | null {
    const entry = this.journal.get(commandId);
    if (!entry || !entry.authorization || entry.record.status !== 'delivered') return null;
    return entry.authorization.body_base64 || null;
  }

  /**
   * The gateway's signed receipt proving this abort was accepted — Issue #3963.
   *
   * This is the artifact that answers the question the envelope cannot. An envelope
   * proves an operator *asked* to abort this run, and it stays valid for its entire
   * TTL regardless of whether the run ever accepted the command — a command the live
   * re-check *refused* leaves an equally valid envelope behind. The receipt is minted
   * by the gateway only after that re-check passed and durable abort intent was
   * recorded, under its own audience and action so an issuance envelope cannot stand
   * in for one.
   *
   * Review finding 1 was that the finalizer had been distinguishing those two cases
   * with a plain `delivery: "accepted"` string written by this pod. Anything in the
   * pod can write that string — the agent's tool surface includes `Bash` — so it
   * proved nothing. The receipt cannot be produced here at all: no worker holds the
   * signing key and this image has no signing path.
   *
   * Same `delivered`-only restriction as {@link authorizationProof}: a settled
   * command's proof has been used, and returning it afterwards would let a later
   * caller present a stale acceptance.
   */
  abortAcceptanceReceipt(commandId: string): string | null {
    const entry = this.journal.get(commandId);
    if (!entry || !entry.abortReceipt || entry.record.status !== 'delivered') return null;
    return entry.abortReceipt;
  }

  /** The only delivery path for proof-bearing commands. Approval is never cached. */
  async deliverAuthorized(commandId: string, handoff: () => void, ready?: () => boolean): Promise<boolean> {
    const entry = this.journal.get(commandId);
    if (!entry || !entry.authorization || entry.checking || entry.record.status !== 'pending') return false;
    entry.checking = true;
    const started = performance.now();
    let allowed = false;
    let receipt: string | null = null;
    let deliveryConsumed = false;
    let deliveryOutcomeUnknown = false;
    try {
      const outcome = await this.revalidate?.(entry.authorization, this.generation);
      // Both shapes are accepted. A bare boolean is the answer for every verb whose
      // decision nothing needs to re-present later; the object form additionally
      // carries the gateway's signed abort receipt (#3963). Narrowed on the object
      // shape rather than on `typeof === 'boolean'` so a future field cannot be read
      // off a boolean as `undefined` and silently mean "absent".
      if (typeof outcome === 'object' && outcome !== null) {
        allowed = outcome.allowed === true;
        deliveryConsumed = outcome.deliveryConsumed === true;
        deliveryOutcomeUnknown = outcome.deliveryOutcomeUnknown === true;
        if (allowed && typeof outcome.abortReceipt === 'string' && outcome.abortReceipt.length > 0) {
          receipt = outcome.abortReceipt;
        }
      } else {
        allowed = outcome === true;
      }
    } catch { /* fail closed */ }
    entry.checking = false;
    if (entry.record.status !== 'pending') return false;
    if (!allowed || performance.now() - started >= MAX_REVALIDATION_MS) {
      if (deliveryOutcomeUnknown || deliveryConsumed) {
        this.settle(commandId, 'unknown', 'queued delivery authority outcome unknown; instruction was not handed off');
        return false;
      }
      this.settle(commandId, 'rejected', 'authorization unavailable or revoked before delivery');
      return false;
    }
    // Runtime readiness may change while authority is checked. A closed
    // boundary leaves the command pending for a later, freshly authorized try.
    if (ready && !ready()) {
      if (deliveryConsumed) this.settle(commandId, 'unknown', 'delivery authority consumed before SDK boundary closed');
      return false;
    }
    // Recorded before the handoff, because the executor reads it *during* the
    // handoff — the abort path writes its sentinel synchronously inside `run()`.
    // Assigning after would leave the receipt absent at the only moment it is read.
    if (receipt !== null) entry.abortReceipt = receipt;
    // No await between the bounded check and SDK handoff. Journal first, so a
    // second caller cannot hand it off again even if the callback throws.
    entry.record.status = 'delivered';
    entry.record.delivered_at = this.isoNow();
    this.touch();
    try { handoff(); } catch {
      entry.record.status = 'unknown';
      entry.record.reason = 'SDK handoff outcome unknown';
      entry.settledAt = this.now();
      this.touch();
      this.prune();
      return false;
    }
    return true;
  }

  /** Hold admission capacity until the delivered executor actually finishes.
   * A gate event can settle the journal before its async continuation returns.
   * That does not authorize evicting its entry or admitting unlimited executors.
   */
  async executeDelivered(commandId: string, executor: () => Promise<void>): Promise<void> {
    const entry = this.journal.get(commandId);
    if (!entry || entry.record.status !== 'delivered' || entry.executing) return;
    entry.executing = true;
    try { await executor(); }
    finally {
      entry.executing = false;
      this.prune();
    }
  }

  /**
   * Settle a command into a terminal status, starting its retention clock.
   *
   * Rejects a non-terminal status so `settle` cannot be used to move an entry
   * back to `pending`, which would make it un-evictable and re-deliverable.
   */
  settle(commandId: string, status: CommandStatus, reason?: string): boolean {
    if (!TERMINAL_STATUSES.has(status)) return false;
    const entry = this.journal.get(commandId);
    if (!entry || (entry.authorization && status === 'applied' && entry.record.status !== 'delivered')) return false;
    entry.record.status = status;
    entry.record.reason = reason ?? entry.record.reason;
    entry.settledAt = this.now();
    this.touch();
    this.prune();
    return true;
  }

  /** Update diagnostics without settling or redelivering an accepted command. */
  annotateDelivered(commandId: string, reason: string): boolean {
    const entry = this.journal.get(commandId);
    if (!entry || entry.record.status !== 'delivered') return false;
    entry.record.reason = reason.slice(0, 1024);
    this.touch();
    return true;
  }

  /** Commands awaiting delivery, in submission order (FIFO — ADR-2). */
  pending(): CommandRecord[] {
    this.prune();
    return [...this.journal.values()]
      .filter((entry) => entry.record.status === 'pending')
      .map((entry) => ({ ...entry.record }));
  }

  private liveCount(action: ControlAction): number {
    let count = 0;
    for (const entry of this.journal.values()) {
      if (entry.record.action === action &&
          (entry.settledAt === null || entry.executing || entry.checking)) count += 1;
    }
    return count;
  }

  /** Set the control phase. Later stories drive this; S1 only ever sets terminal. */
  setPhase(phase: ControlPhase): void {
    this.phase = phase;
    this.touch();
  }

  /**
   * Record the number of tool invocations currently admitted.
   *
   * Left `null` by S1 on purpose. A reported `0` would read as "no tools are
   * running", which is a quiescence claim this story cannot substantiate — and
   * an unsubstantiated quiescence claim is exactly what the pause design forbids.
   */
  setActiveToolCount(count: number | null): void {
    this.activeToolCount = count;
    this.touch();
  }

  /** The full state payload. */
  snapshot(): ControlStateSnapshot {
    this.prune();
    return {
      generation: this.generation,
      state: this.phase,
      capabilities: this.capabilities(),
      active_tool_count: this.activeToolCount,
      updated_at: new Date(this.updatedAt).toISOString(),
      commands: [...this.journal.values()].map((entry) => ({ ...entry.record })),
    };
  }

  /**
   * Drop settled entries past their retention window or over the count cap.
   *
   * Only settled entries are eligible. The count cap evicts oldest-settled
   * first, which insertion order already gives us. Pending and delivered entries
   * are skipped entirely: a delivered-but-unsettled command is still live work,
   * and a pending one has an outstanding instruction behind it.
   */
  private prune(): void {
    const cutoff = this.now() - this.terminalRetentionMs;
    for (const [id, entry] of this.journal) {
      if (entry.settledAt !== null && !entry.executing && !entry.checking && entry.settledAt < cutoff) {
        this.journal.delete(id);
      }
    }

    const settled = [...this.journal.entries()].filter(([, entry]) => entry.settledAt !== null && !entry.executing && !entry.checking);
    const excess = settled.length - this.maxTerminal;
    for (let i = 0; i < excess; i += 1) {
      this.journal.delete(settled[i][0]);
    }
  }

  private touch(): void {
    this.updatedAt = this.now();
  }

  private isoNow(): string {
    return new Date(this.now()).toISOString();
  }
}

/**
 * Fingerprint a command payload for idempotency comparison.
 *
 * Deliberately not a hash: the payloads are small and bounded by the gateway's
 * schema, and a plain canonical string keeps a conflict debuggable without
 * reversing a digest. Keys are sorted so field order in the JSON cannot make one
 * intent look like two.
 */
export function fingerprintPayload(payload: Record<string, unknown>): string {
  const keys = Object.keys(payload).sort();
  return keys.map((key) => `${key}=${String(payload[key])}`).join(' ');
}
