/** Keep original operation leases alive while this agent runtime is alive.
 * Workload-independent: no model, engine, GPU or job-duration assumptions.
 */
export type HeartbeatReply = { status: number; body: unknown };
type Entry = { operationId: string; pending: boolean; timer?: ReturnType<typeof setTimeout> };
const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
const TERMINAL = new Set(['succeeded', 'failed', 'cancelled', 'unknown']);

export class ExecutionHeartbeat {
  private entries = new Map<string, Entry>();
  private stopped = false;

  constructor(
    private send: (path: string, operationId: string) => Promise<HeartbeatReply>,
    private log: (message: string) => void,
    private intervalMs = 60_000,
  ) {}

  observe(path: string, status: number, body: unknown): void {
    if (this.stopped || status !== 200 || !body || typeof body !== 'object') return;
    const value = body as Record<string, unknown>;
    const id = value.operation_id;
    if (typeof id !== 'string' || !UUID.test(id)) return;
    const old = this.entries.get(path);
    if (TERMINAL.has(String(value.operation_state))) {
      if (old?.operationId === id) this.remove(path, old, 'terminal');
      return;
    }
    if (value.operation_state !== 'running' || old?.operationId === id) return;
    if (old) this.remove(path, old, 'operation changed');
    const entry: Entry = { operationId: id, pending: false };
    this.entries.set(path, entry);
    this.log(`execution heartbeat started operation_id=${id} interval_seconds=${this.intervalMs / 1000}`);
    this.schedule(path, entry);
  }

  stop(): void {
    this.stopped = true;
    for (const [path, entry] of this.entries) this.remove(path, entry, 'runtime stopped');
  }

  private remove(path: string, entry: Entry, reason: string): void {
    clearTimeout(entry.timer);
    if (this.entries.get(path) === entry) this.entries.delete(path);
    this.log(`execution heartbeat stopped operation_id=${entry.operationId} reason=${reason}`);
  }

  private schedule(path: string, entry: Entry): void {
    if (this.stopped || this.entries.get(path) !== entry) return;
    entry.timer = setTimeout(() => { void this.tick(path, entry); }, this.intervalMs);
    entry.timer.unref?.();
  }

  private async tick(path: string, entry: Entry): Promise<void> {
    if (this.stopped || this.entries.get(path) !== entry || entry.pending) return;
    entry.pending = true;
    try {
      const reply = await this.send(path, entry.operationId);
      if (this.stopped || this.entries.get(path) !== entry) return;
      // Authority loss, expired lease, cancellation, missing operation or an
      // incompatible endpoint cannot be healed by blindly renewing forever.
      if ([400, 401, 403, 404, 409, 422].includes(reply.status)) {
        this.remove(path, entry, `refused status=${reply.status}`);
        return;
      }
      const value = reply.body as Record<string, unknown> | null;
      if (reply.status !== 200 || !value || value.operation_id !== entry.operationId) {
        this.log(`execution heartbeat unavailable operation_id=${entry.operationId} status=${reply.status}`);
      } else if (TERMINAL.has(String(value.operation_state))) {
        this.remove(path, entry, 'terminal');
      } else {
        this.log(`execution heartbeat renewed operation_id=${entry.operationId} expires_at=${value.lease_expires_at} runtime_deadline=${value.runtime_deadline}`);
      }
    } catch {
      this.log(`execution heartbeat unavailable operation_id=${entry.operationId} reason=transport`);
    } finally {
      entry.pending = false;
      this.schedule(path, entry);
    }
  }
}
