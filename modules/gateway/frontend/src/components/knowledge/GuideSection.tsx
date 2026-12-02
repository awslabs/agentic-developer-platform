import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import type { ProductGuide, ProductGuideSection } from '@/services/knowledge';
import { sourceFileUrl } from './sourceFileUrl';

export function guideProse(section: ProductGuideSection) {
  // Compatibility with admitted guides produced before excerpts were separated.
  return section.body.split(/\n\nCurrent cited source \(/)[0];
}

export function GuideSection({ guide, section }: { guide: ProductGuide; section: ProductGuideSection }) {
  const paths = section.source_paths ?? [];
  const legacyEvidence = section.body.slice(guideProse(section).length).trim();
  const citationLink = (href: string | undefined) => {
    if (!href) return null;
    const match = href.match(/^([^#]+)#L([1-9][0-9]*)(?:-L?([1-9][0-9]*))?$/);
    if (!match || !paths.includes(match[1])) return null;
    return sourceFileUrl(guide.source_url, match[1], section.source_revision, Number(match[2]));
  };
  return <section>
    <h4 className="mb-4 text-xl font-semibold">{section.title}</h4>
    <div className="live-markdown max-w-none overflow-x-auto break-words text-sm leading-7">
      <ReactMarkdown skipHtml remarkPlugins={[remarkGfm]} components={{
        img: () => null,
        a: ({ href, children }) => {
          const url = citationLink(href);
          return url ? <a href={url} target="_blank" rel="noopener noreferrer">{children}</a> : <span>{children}</span>;
        },
      }}>{guideProse(section)}</ReactMarkdown>
    </div>
    <div className="mt-6 border-t pt-3 text-sm">
      <h5 className="font-semibold">Supporting source</h5>
      <ul className="mt-2 space-y-1">{[...new Set(paths)].map(path => {
        const index = paths.indexOf(path);
        const url = sourceFileUrl(guide.source_url, path, section.source_revision, section.source_excerpts?.[index]?.first_line);
        return <li key={`${path}:${index}`}>{url
          ? <a className="break-all text-blue-600 underline dark:text-blue-400" href={url} target="_blank" rel="noopener noreferrer">{path}</a>
          : <span className="break-all">{path}</span>}</li>;
      })}</ul>
      <details className="mt-3"><summary className="cursor-pointer">Source details and excerpts</summary>
        <p className="mt-2 break-all">Source revision {section.source_revision}; {section.citations.length} versioned citation(s).</p>
        {section.source_excerpts?.map((excerpt, index) => <div key={`${excerpt.path}:${index}`} className="mt-3">
          <p>{excerpt.path}: lines {excerpt.first_line}–{excerpt.last_line}</p>
          <pre className="mt-1 max-h-80 overflow-auto whitespace-pre-wrap rounded bg-gray-100 p-3 dark:bg-gray-900">{excerpt.text}</pre>
        </div>)}
        {legacyEvidence && <pre className="mt-3 max-h-80 overflow-auto whitespace-pre-wrap rounded bg-gray-100 p-3 dark:bg-gray-900">{legacyEvidence}</pre>}
      </details>
    </div>
  </section>;
}
