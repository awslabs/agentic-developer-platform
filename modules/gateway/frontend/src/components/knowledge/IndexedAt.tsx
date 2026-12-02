export function IndexedAt({ value }: { value?: string | null }) {
  return <span>Last indexed: {value && Number.isFinite(Date.parse(value))
    ? <time dateTime={value}>{new Date(value).toLocaleString()}</time> : 'Not recorded'}</span>;
}
