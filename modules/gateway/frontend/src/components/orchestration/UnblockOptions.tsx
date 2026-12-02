/**
 * What a person can do about a node that stopped moving (issue #9691).
 *
 * The server computes `node.unblock_options` from the same read model the rest of the
 * panel shows, so this component never guesses: it renders the engine's observation,
 * then every option with its effect, who may take it, the exact CLI command (copyable,
 * so a Dev Box agent can run it) and the dashboard location. The one operation driven
 * from here is the revision-bound review recovery (preview, then accept exactly the
 * previewed snapshot); node resume, gate decisions and flow execution already have their
 * own controls, which the option text points at.
 */
import { useRef, useState } from 'react';
import { useParams } from 'react-router-dom';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { acceptReviewRecovery, getCurrentPlanVersion, previewReviewRecovery, type ReviewRecoveryPreview, type ReviewRecoveryRequest } from '@/services/orchestration';
import { usePermissions } from '@/hooks/usePermissions';
import { Permission } from '@/types';
import type { GraphNode, ReviewHistory, UnblockOption } from '@/types/orchestration';
import { Alert, Button, Input, Textarea } from '@/components/ui';

const actorLabel: Record<UnblockOption['actor'], string> = { owner: 'owner', platform_admin: 'platform admin', engine: 'engine' };

function errorText(error: unknown): string {
  if (error instanceof Error) return error.message;
  return 'The gateway refused the request.';
}

function CopyCommand({ command }: { command: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="mt-1 flex items-start gap-2">
      <code className="block flex-1 whitespace-pre-wrap break-all rounded bg-gray-100 px-2 py-1 text-xs dark:bg-gray-800">{command}</code>
      <Button
        type="button"
        size="sm"
        variant="secondary"
        onClick={async () => {
          try { await navigator.clipboard?.writeText(command); setCopied(true); setTimeout(() => setCopied(false), 1500); } catch { /* clipboard unavailable */ }
        }}
      >
        {copied ? 'Copied' : 'Copy'}
      </Button>
    </div>
  );
}

function ReviewRecoveryForm({ node, flowId }: { node: GraphNode; flowId: string }) {
  const queryClient = useQueryClient();
  const [head, setHead] = useState('');
  const [reason, setReason] = useState('');
  const [preview, setPreview] = useState<ReviewRecoveryPreview | null>(null);
  const [request, setRequest] = useState<ReviewRecoveryRequest | null>(null);
  // Every edit starts a new input generation; a preview answer for an older generation is
  // discarded, so acceptance can only ever submit what the form shows.
  const generation = useRef(0);
  const invalidate = () => { generation.current += 1; setPreview(null); setRequest(null); };
  const runs = node.execution_history?.runs ?? [];
  const runId = runs.length ? runs[runs.length - 1].invocation_id : node.run_id ?? null;
  const headOk = /^[a-f0-9]{40}$/.test(head.trim());
  const reasonOk = reason.trim().length >= 10 && reason.trim().length <= 2000;

  const previewMutation = useMutation({
    mutationFn: async () => {
      const started = generation.current;
      const planVersion = await getCurrentPlanVersion(flowId);
      if (planVersion === null) throw new Error('The flow\'s current plan version could not be read.');
      if (!runId) throw new Error('No worker run is recorded for this node.');
      const body: ReviewRecoveryRequest = {
        expected_attempt: node.attempts, expected_plan_version: planVersion, expected_run_id: runId,
        expected_head_sha: head.trim(), reason: reason.trim(),
      };
      const result = await previewReviewRecovery(node.id, body);
      return { result, body, started };
    },
    onSuccess: ({ result, body, started }) => {
      if (started !== generation.current) return; // inputs changed while the preview was pending
      setRequest(body);
      setPreview(result);
    },
  });
  const previewMatchesInputs = Boolean(preview && request && request.expected_head_sha === head.trim() && request.reason === reason.trim());
  const acceptMutation = useMutation({
    mutationFn: async () => {
      if (!request || !preview) throw new Error('Preview first.');
      return acceptReviewRecovery(node.id, { ...request, expected_snapshot: preview.snapshot });
    },
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ['orchestration', 'flow-graph', flowId] });
    },
  });

  return (
    <form
      className="mt-2 space-y-2 rounded border border-blue-200 p-2 dark:border-blue-800"
      aria-label={`Re-review the current ${node.repository_connection?.provider === 'gitlab' ? 'merge' : 'pull'} request head`}
      onSubmit={event => { event.preventDefault(); previewMutation.mutate(); }}
    >
      <Input
        id={`unblock-head-${node.id}`}
        label={`Current ${node.repository_connection?.provider === 'gitlab' ? 'merge' : 'pull'} request head SHA`}
        value={head}
        onChange={event => { setHead(event.target.value); invalidate(); }}
        disabled={previewMutation.isPending || acceptMutation.isPending}
        placeholder="40 hexadecimal characters, from the current commit"
      />
      <Textarea
        id={`unblock-reason-${node.id}`}
        label="Why the head is ready for review"
        value={reason}
        onChange={event => { setReason(event.target.value); invalidate(); }}
        disabled={previewMutation.isPending || acceptMutation.isPending}
        placeholder="At least 10 characters; recorded on the decision"
      />
      <p className="text-xs text-gray-600 dark:text-gray-400">Replaces run {runId ?? 'unknown'} on attempt {node.attempts}. Attempts and receipts are preserved.</p>
      <div className="flex flex-wrap gap-2">
        <Button type="submit" size="sm" disabled={!headOk || !reasonOk || previewMutation.isPending}>
          {previewMutation.isPending ? 'Previewing…' : 'Preview review recovery'}
        </Button>
        {previewMatchesInputs && !acceptMutation.isSuccess && (
          <Button type="button" size="sm" variant="primary" disabled={acceptMutation.isPending} onClick={() => acceptMutation.mutate()}>
            {acceptMutation.isPending ? 'Accepting…' : 'Accept exactly this preview'}
          </Button>
        )}
      </div>
      {previewMatchesInputs && preview && !acceptMutation.isSuccess && (
        <p className="text-xs" data-testid="review-recovery-preview">
          Preview snapshot <code>{preview.snapshot.slice(0, 12)}…</code>; next action: {preview.next_action ?? 'fresh review'}.
        </p>
      )}
      {acceptMutation.isSuccess && <Alert variant="success">A fresh review of the current head is authorized. The engine dispatches it on its next check.</Alert>}
      {(previewMutation.isError || acceptMutation.isError) && (
        <Alert variant="error">{errorText(previewMutation.error ?? acceptMutation.error)} Nothing was changed.</Alert>
      )}
    </form>
  );
}

const shortSha = (sha: string | null) => (sha ? sha.slice(0, 8) : 'unknown head');

/** #9694: what each attempt did, so "attempts exhausted" is never the whole story. */
function ReviewHistoryList({ history }: { history: ReviewHistory }) {
  return (
    <div className="mt-1 text-xs text-amber-900 dark:text-amber-100" data-testid="review-history">
      <p className="font-medium">What happened</p>
      <p>{history.summary}</p>
      <ol className="list-decimal space-y-0.5 pl-5">
        {history.attempts.map(attempt => (
          <li key={attempt.run_id} data-testid={`review-attempt-${attempt.sequence}`}>
            <span className="font-medium">{attempt.action === 'repair' ? 'Repair' : 'Review'}</span> of <code>{shortSha(attempt.head_sha)}</code>
            {attempt.dispatched_at && <> at {new Date(attempt.dispatched_at).toLocaleString()}</>}: {attempt.outcome}
            {attempt.run_status && attempt.run_status !== 'complete' && <> Worker {attempt.run_status}.</>}
          </li>
        ))}
      </ol>
      {history.truncated && <p>Only the first {history.attempts.length} attempts are shown.</p>}
    </div>
  );
}

/** Rendered only when a node carries options, so panels for healthy nodes never need auth or router context. */
function OptionList({ node, options }: { node: GraphNode; options: UnblockOption[] }) {
  const { flowId } = useParams<{ flowId: string }>();
  const { hasPermission } = usePermissions();
  const applicable = options.filter(option => option.applicable);
  const notNow = options.filter(option => !option.applicable);
  const observation = options[0].why;
  const mayAct = hasPermission(Permission.PLAN_APPROVE);
  return (
    <section aria-label="Unblock options" className="mt-2 rounded border border-amber-300 bg-amber-50 p-2 text-sm dark:border-amber-700 dark:bg-amber-950" data-testid={`unblock-${node.node_ref}`}>
      <p className="font-medium text-amber-900 dark:text-amber-200">What the engine observed</p>
      <p className="text-xs text-amber-900 dark:text-amber-100">{observation}</p>
      {node.review_history && <ReviewHistoryList history={node.review_history} />}
      <p className="mt-2 font-medium text-amber-900 dark:text-amber-200">What you can do</p>
      {applicable.length === 0 && <p className="text-xs">Nothing is applicable right now; the options below say why.</p>}
      <ol className="list-decimal space-y-2 pl-5 text-xs">
        {applicable.map(option => (
          <li key={option.code} data-testid={`unblock-option-${option.code}`}>
            <span className="font-medium">{option.title}</span> <span className="text-gray-600 dark:text-gray-400">({actorLabel[option.actor]})</span>
            <p>{option.effect}</p>
            {option.cli && <CopyCommand command={option.cli} />}
            {option.ui && <p className="mt-1 text-gray-600 dark:text-gray-400">Dashboard: {option.ui}</p>}
            {!option.cli && !option.ui && option.api && (
              <p className="mt-1 text-gray-600 dark:text-gray-400">
                API: {option.api.method} {option.api.path}
                {option.api.body_fields.length > 0 && <> with body fields {option.api.body_fields.join(', ')}</>}
              </p>
            )}
            {option.code === 'review_recovery' && flowId && mayAct && <ReviewRecoveryForm node={node} flowId={flowId} />}
          </li>
        ))}
      </ol>
      {notNow.length > 0 && (
        <ul className="mt-2 space-y-1 pl-1 text-xs text-gray-700 dark:text-gray-300">
          {notNow.map(option => {
            const reason = option.preconditions.find(check => check.met === false)?.detail ?? 'Its preconditions are not met.';
            return <li key={option.code} data-testid={`unblock-not-now-${option.code}`}>Not now: <span className="font-medium">{option.title}</span>. {reason}</li>;
          })}
        </ul>
      )}
    </section>
  );
}

export function UnblockOptions({ node }: { node: GraphNode }) {
  const options = node.unblock_options ?? [];
  if (!options.length) return null;
  return <OptionList node={node} options={options} />;
}
