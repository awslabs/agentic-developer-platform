export function sourceFileUrl(repository: string | undefined, file: string, revision: string, line?: number) {
  if (!repository || !revision || !file || file.startsWith('/') || file.includes('\\')
    || file.split('/').some(part => !part || part === '.' || part === '..') || /[\x00-\x1f]/.test(file)) return null;
  try {
    const url = new URL(repository);
    if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash) return null;
    const segments = url.pathname.split('/').filter(Boolean);
    const github = url.hostname === 'github.com' && segments.length === 2;
    const gitlab = (url.hostname === 'gitlab.com' && segments.length >= 2)
      || (url.origin === window.location.origin && segments[0] === 'gitlab' && segments.length >= 3);
    if (!github && !gitlab) return null;
    return `${url.origin}${url.pathname.replace(/\/$/, '').replace(/\.git$/, '')}/${gitlab ? '-/' : ''}blob/${encodeURIComponent(revision)}/${file.split('/').map(encodeURIComponent).join('/')}${line ? `#L${line}` : ''}`;
  } catch { return null; }
}

