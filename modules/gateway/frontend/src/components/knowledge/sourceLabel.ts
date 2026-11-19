/** Keep managed repository namespaces in provenance, not in everyday labels. */
export function sourceLabel(name: string, type = 'repo') {
  return type === 'repo' && name.startsWith('tenant-') ? name.split('/').pop() || name : name;
}
