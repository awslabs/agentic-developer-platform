/**
 * ChatMessageRenderer — renders a single chat message with markdown support.
 *
 * Issue #97 Phase 1: Uses react-markdown + rehype-highlight for syntax
 * highlighting and remark-gfm for GitHub-flavored markdown (tables, etc.).
 */

import ReactMarkdown from 'react-markdown';
import rehypeHighlight from 'rehype-highlight';
import remarkGfm from 'remark-gfm';
import { ProductExplore } from '@/components/knowledge/ProductExplore';
import { CodeBlock } from './CodeBlock';
import { TypingIndicator } from './TypingIndicator';
import type { ChatMessage } from '@/types/chat';
import type { ComponentPropsWithoutRef } from 'react';

interface ChatMessageRendererProps {
  message: ChatMessage;
}

const EVIDENCE_STATUS_LABELS = {
  ok: 'Sources reported available',
  empty: 'No records reported in the covered window',
  denied: 'Permission denied: records were not available to this request',
  unavailable: 'Source unavailable: missing records cannot be treated as empty',
  partial: 'Partial results: some sources or pages are missing',
} as const;

function safeEvidenceUrl(href: string): string | null {
  if (href.length > 2048 || /[\x00-\x1f\\]/.test(href)) return null;
  if (/^\/(?!\/)/.test(href)) return href;
  if (!/^https:\/\//i.test(href)) return null;
  try {
    const url = new URL(href);
    return url.protocol === 'https:' && !url.username && !url.password ? url.href : null;
  } catch {
    return null;
  }
}

export function ChatMessageRenderer({ message }: ChatMessageRendererProps) {
  const isUser = message.role === 'user';
  const isSystem = message.role === 'system';
  const isError = message.status === 'error';
  const isStreaming = message.status === 'streaming';
  const evidence = message.evidence && message.evidence.status in EVIDENCE_STATUS_LABELS ? message.evidence : null;
  const coverage = Array.isArray(evidence?.coverage) ? evidence.coverage.filter(entry => entry && typeof entry.source === 'string') : [];
  const sources = Array.isArray(evidence?.sources) ? evidence.sources.filter(entry => entry && typeof entry.url === 'string') : [];
  const hasGaps = coverage.some(entry => ['denied', 'unavailable', 'partial'].includes(entry.status));
  const productAnswer = evidence?.product_answer;
  const productIncomplete = productAnswer && (productAnswer.coverage.status === 'partial' ||
    productAnswer.mixed_revisions.length > 0 || productAnswer.truncation.truncated);
  const sourceLinks = sources.map(source => ({ label: source.label, href: safeEvidenceUrl(source.url) }))
    .filter((source): source is { label: string; href: string } => typeof source.label === 'string' && !!source.href);

  const reportedStatus = evidence?.has_more || productIncomplete || (hasGaps && (evidence?.status === 'ok' || evidence?.status === 'empty'))
    ? 'partial' : evidence?.status;
  const coverageLabel = reportedStatus === 'empty' && !coverage.length && !productAnswer
    ? 'Empty reported; source coverage unverified'
    : reportedStatus === 'ok' && !coverage.length && !productAnswer
      ? 'Available reported; source coverage unverified'
      : reportedStatus ? EVIDENCE_STATUS_LABELS[reportedStatus] : null;

  if (isSystem) {
    return (
      <div className="flex justify-center my-2" data-testid="system-message">
        <span className="text-xs text-gray-400 dark:text-gray-500 bg-gray-100 dark:bg-gray-800 rounded-full px-3 py-1">
          {message.content}
        </span>
      </div>
    );
  }

  return (
    <div
      className={`flex ${isUser ? 'justify-end' : 'justify-start'} mb-4`}
      data-testid={`message-${message.role}`}
    >
      <div
        className={`
          max-w-[80%] rounded-2xl px-4 py-3
          ${
            isUser
              ? 'bg-primary-600 text-white rounded-br-md'
              : isError
                ? 'bg-red-50 dark:bg-red-900/20 text-red-800 dark:text-red-200 border border-red-200 dark:border-red-800 rounded-bl-md'
                : 'bg-white dark:bg-gray-800 text-gray-900 dark:text-white border border-gray-200 dark:border-gray-700 rounded-bl-md'
          }
        `}
      >
        {/* Message content */}
        {message.content ? (
          <div
            className={`prose prose-sm max-w-none ${
              isUser
                ? 'prose-invert'
                : 'dark:prose-invert'
            }`}
            data-testid="message-content"
          >
            <ReactMarkdown
              remarkPlugins={[remarkGfm]}
              rehypePlugins={[rehypeHighlight]}
              components={{
                // Custom code block rendering with copy button
                pre({ children }) {
                  return <>{children}</>;
                },
                code({ className, children, ...props }: ComponentPropsWithoutRef<'code'> & { inline?: boolean }) {
                  // If wrapped in pre → block code
                  const isInline = !className;
                  if (isInline) {
                    return (
                      <code
                        className="bg-gray-100 dark:bg-gray-700 rounded px-1.5 py-0.5 text-sm font-mono"
                        {...props}
                      >
                        {children}
                      </code>
                    );
                  }
                  return <CodeBlock className={className}>{children}</CodeBlock>;
                },
                // Style tables
                table({ children }) {
                  return (
                    <div className="overflow-x-auto my-2">
                      <table className="min-w-full text-sm">{children}</table>
                    </div>
                  );
                },
                // External links open in new tab
                a({ href, children, ...props }) {
                  return (
                    <a
                      href={href}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-primary-600 dark:text-primary-400 underline"
                      {...props}
                    >
                      {children}
                    </a>
                  );
                },
              }}
            >
              {message.content}
            </ReactMarkdown>
          </div>
        ) : null}

        {!isUser && message.status === 'complete' && productAnswer?.architecture_view &&
          <div className="mt-3 min-w-0" aria-label="Product architecture answer">
            <ProductExplore key={productAnswer.architecture_view.product_id} productId={productAnswer.architecture_view.product_id}
              sourceIds={productAnswer.architecture_view.source_ids?.length ? productAnswer.architecture_view.source_ids : undefined}
              emptyState={<p>Open this Product’s Knowledge tab to check repository connections and architecture indexing.</p>} />
          </div>}

        {/* Streaming indicator */}
        {isStreaming && !message.content && (
          <TypingIndicator toolUse={message.toolUse} />
        )}

        {isStreaming && !evidence && <p className="text-xs">Checking sources; citations are not ready.</p>}

        {/* Tool use indicator below content when streaming */}
        {isStreaming && message.content && message.toolUse && (
          <div className="mt-2 pt-2 border-t border-gray-100 dark:border-gray-700">
            <TypingIndicator toolUse={message.toolUse} />
          </div>
        )}

        {/* Error reason */}
        {isError && message.errorReason && (
          <p className="text-xs mt-2 opacity-75" data-testid="error-reason">
            Error: {message.errorReason}
          </p>
        )}

        {!isUser && (message.status === 'complete' || (isError && evidence)) && (
          <section aria-label="Answer evidence" className="mt-3 border-t border-gray-200 pt-2 text-xs dark:border-gray-700">
            {evidence ? (
              <>
                <p>{coverageLabel}</p>
                <p>Window: {evidence.from && evidence.to && evidence.timezone
                  ? `${evidence.from} (inclusive) to ${evidence.to} (exclusive); ${evidence.timezone}`
                  : 'Window or timezone not reported'}</p>
                <p>Freshness: {evidence.observed_at ? `Observed at ${evidence.observed_at}` : 'Not reported'}</p>
                {coverage.length > 0 && (
                  <ul aria-label="Source coverage" className="list-disc pl-4">
                    {coverage.map((entry, index) => (
                      <li key={`${entry.source}-${index}`}>{entry.source}: {entry.status}{entry.reason ? ` (${entry.reason})` : ''}</li>
                    ))}
                  </ul>
                )}
                {evidence.has_more && <p>More pages remain; this window is incomplete.</p>}
                {sourceLinks.length > 0 ? (
                  <ul aria-label="Source links" className="list-disc pl-4">
                    {sourceLinks.map((source, index) => (
                      <li key={`${source.href}-${index}`}><a href={source.href} target="_blank" rel="noopener noreferrer" className="underline">{source.label}</a></li>
                    ))}
                  </ul>
                ) : <p>Source links not reported.</p>}
                {productAnswer && <>
                  <p>Product coverage: {productAnswer.coverage.status}.</p>
                  {productAnswer.coverage.missing_sources.length > 0 &&
                    <p>Missing sources: {productAnswer.coverage.missing_sources.join(', ')}.</p>}
                  {productAnswer.coverage.unavailable_services.length > 0 &&
                    <p>Unavailable services: {productAnswer.coverage.unavailable_services.join(', ')}.</p>}
                  {productAnswer.truncation.truncated && <p>Some cited claims were omitted by answer limits.</p>}
                  {productAnswer.mixed_revisions.length > 0 && <ul aria-label="Mixed source revisions" className="list-disc pl-4">
                    {productAnswer.mixed_revisions.map(item => <li key={item.source_id}>
                      {item.source_id}: {item.revisions.join(', ')}
                    </li>)}
                  </ul>}
                  <ol aria-label="Product claim citations" className="list-decimal pl-4">
                    {productAnswer.sections[0].claims.map((claim, index) => {
                      const citationId = `${message.id}-citation-${index}`;
                      return <li key={claim.citation_id}>
                        <a href={`#${citationId}`} className="underline" onClick={() => document.getElementById(citationId)?.focus()}>
                          Citation {index + 1}
                        </a>{' '}{claim.text}
                        <div id={citationId} tabIndex={-1} aria-label={`Citation ${index + 1} source`}>
                          {claim.kind === 'indexed_passage' ? 'Indexed source excerpt' :
                            `${claim.kind} ${claim.source_id} · native revision ${claim.native_revision} · analyzed revision ${claim.analyzed_revision}`}
                          <ul aria-label={`Citation ${index + 1} references`} className="list-disc pl-4">
                            {claim.evidence.map((ref, refIndex) => {
                              const href = safeEvidenceUrl(ref.url ?? ref.label);
                              return <li key={`${ref.label}-${refIndex}`}>
                                {href ? <a href={href} target="_blank" rel="noopener noreferrer" className="underline" title={ref.label}>{claim.kind === 'indexed_passage' ? 'Open source' : ref.label}</a> : ref.label}
                              </li>;
                            })}
                          </ul>
                          {claim.corrections?.map(correction => <p key={correction.revision}>
                            Correction revision {correction.revision}: {correction.summary}
                            {correction.conflicting_inference && ' (conflicts with inferred claim)'}
                          </p>)}
                        </div>
                      </li>;
                    })}
                  </ol>
                </>}
              </>
            ) : <p>Source window, freshness and coverage not reported for this answer.</p>}
          </section>
        )}
        {/* Timestamp */}
        <div
          className={`text-xs mt-1 ${
            isUser ? 'text-primary-200' : 'text-gray-400 dark:text-gray-500'
          }`}
        >
          {new Date(message.timestamp).toLocaleTimeString([], {
            hour: '2-digit',
            minute: '2-digit',
          })}
        </div>
      </div>
    </div>
  );
}
