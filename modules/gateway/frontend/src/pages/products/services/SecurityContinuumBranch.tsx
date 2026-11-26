import { useEffect, useRef, useState } from 'react';
import { getSecurityContinuumBranches, type SecurityContinuumBranches } from '@/services/l5Services';
import type { RecordReference } from '@/services/products';

interface Props {
  capability?: 'code_review' | 'vulnerability_remediation';
  productId: string;
  projectId: string;
  sources: RecordReference[];
  source?: RecordReference;
  registeredRevisionSources?: RecordReference[];
  value?: RecordReference;
  disabled: boolean;
  sourceName: (source: RecordReference) => string;
  onChange: (source: RecordReference | undefined, userChoice?: boolean) => void;
  onReadyChange: (ready: boolean) => void;
  onSourceChange?: (source: RecordReference) => void;
}
const repositoryKey = (ref?: RecordReference) => ref ? JSON.stringify([
  ref.tenant_id, ref.project_id, ref.source_connection_id, ref.record_id,
]) : '';

export default function SecurityContinuumBranch({ capability = 'vulnerability_remediation', productId, projectId, sources, source, registeredRevisionSources = [], value, disabled, sourceName, onChange, onReadyChange, onSourceChange }: Props) {
  const repositories = sources.filter((source, index, all) => source.record_type === 'repository_commit'
    && all.findIndex(other => other.record_type === 'repository_commit' && repositoryKey(other) === repositoryKey(source)) === index);
  const selected = value ? repositories.find(source => repositoryKey(source) === repositoryKey(value))
    : source ? repositories.find(candidate => repositoryKey(candidate) === repositoryKey(source))
      : repositories.length === 1 ? repositories[0] : undefined;
  const registeredRevision = Boolean(selected && registeredRevisionSources.some(ref => repositoryKey(ref) === repositoryKey(selected)
    && ref.record_revision === selected.record_revision));
  const requestKey = JSON.stringify([productId, projectId, selected ?? null, capability, registeredRevision]);
  const [reload, setReload] = useState(0);
  const [state, setState] = useState<{ key: string; page?: SecurityContinuumBranches; loading: boolean; error: string }>({ key: '', loading: false, error: '' });
  const live = useRef({ value, onChange, onReadyChange });
  live.current = { value, onChange, onReadyChange };
  const generation = useRef(0);

  useEffect(() => {
    let active = true;
    const request = ++generation.current;
    const [product, project, source, assessment, registered] = JSON.parse(requestKey) as [string, string, RecordReference | null, Props['capability'], boolean];
    live.current.onReadyChange(false);
    setState({ key: requestKey, loading: Boolean(source) && !registered, error: '' });
    if (!source) return () => { active = false; };
    if (registered) {
      // Managed GitLab scans use the registered immutable source. They do not
      // have the moving-branch occurrence/publication contract used by GitHub.
      if (live.current.value?.record_revision) {
        setState({ key: requestKey, loading: false, error: 'This source uses its registered revision. Review the existing branch choice before saving.' });
        return () => { active = false; };
      }
      if (live.current.value) live.current.onChange(undefined);
      live.current.onReadyChange(true);
      return () => { active = false; };
    }
    void getSecurityContinuumBranches(product, project, source, 1, live.current.value?.record_revision, assessment === 'code_review' ? assessment : undefined).then(page => {
      if (!active || request !== generation.current) return;
      if (page.source_connection_id !== source.source_connection_id || page.repository_id !== source.record_id
        || !page.branches.some(branch => branch.name === page.default_branch)) throw new Error('Branch response does not match the repository');
      setState({ key: requestKey, page, loading: false, error: '' });
      const branch = live.current.value?.record_revision || page.default_branch;
      if (!page.branches.some(item => item.name === branch)) return;
      if (!live.current.value?.record_revision) live.current.onChange({ ...source, record_type: 'repository_branch', record_revision: branch });
      live.current.onReadyChange(true);
    }).catch(() => {
      if (active && request === generation.current) setState({ key: requestKey, loading: false, error: 'Repository branches could not be loaded. Reload branches or check the Product’s repository connection.' });
    });
    return () => { active = false; };
  }, [requestKey, reload]);

  const current = state.key === requestKey ? state : { key: requestKey, loading: Boolean(selected), error: '' };
  const page = current.page;
  const branch = value?.record_revision ?? '';
  const unavailable = Boolean(branch && page && !page.branches.some(item => item.name === branch));
  async function more() {
    if (!selected || !page?.next_page || current.loading) return;
    const request = generation.current;
    setState(previous => ({ ...previous, loading: true, error: '' }));
    try {
      const next = await getSecurityContinuumBranches(productId, projectId, selected, page.next_page, undefined, capability === 'code_review' ? capability : undefined);
      if (request !== generation.current) return;
      if (next.source_connection_id !== page.source_connection_id || next.repository_id !== page.repository_id
        || next.default_branch !== page.default_branch || next.page !== page.next_page) throw new Error('Branch page changed');
      const branches = [...page.branches, ...next.branches.filter(item => !page.branches.some(known => known.name === item.name))];
      setState({ key: requestKey, page: { ...next, branches }, loading: false, error: '' });
    } catch {
      if (request === generation.current) setState(previous => ({ ...previous, loading: false, error: 'More branches could not be loaded. The current selection is retained.' }));
    }
  }
  return <fieldset aria-label={capability === 'code_review' ? 'Code scanning branch selection' : 'Continuum branch selection'} disabled={disabled}>
    <div className="security-form-grid">
      <label>{capability === 'code_review' ? 'Repository' : 'Continuum repository'}<select aria-label={capability === 'code_review' ? 'Repository' : 'Continuum repository'} value={repositoryKey(selected)} onChange={event => {
        const source = repositories.find(item => repositoryKey(item) === event.target.value);
        onReadyChange(false);
        if (source) onSourceChange?.(source);
        onChange(source ? { ...source, record_type: 'repository_branch', record_revision: '' } : undefined, true);
      }}>
        <option value="">Choose a repository</option>
        {repositories.map(source => <option key={repositoryKey(source)} value={repositoryKey(source)}>{sourceName(source)}</option>)}
      </select></label>
      {!registeredRevision && <label>{capability === 'code_review' ? 'Scan branch' : 'Scan and PR target branch'}<select aria-label={capability === 'code_review' ? 'Scan branch' : 'Scan and PR target branch'} value={branch} disabled={disabled || !page || current.loading} onChange={event => {
        if (!selected || !page?.branches.some(item => item.name === event.target.value)) return;
        onChange({ ...selected, record_type: 'repository_branch', record_revision: event.target.value }, true);
        onReadyChange(true);
      }}>
        <option value="">{current.loading ? 'Loading branches…' : 'Choose a branch'}</option>
        {branch && !page?.branches.some(item => item.name === branch) && <option value={branch} disabled>{branch}{unavailable ? ' (unavailable)' : ''}</option>}
        {page?.branches.map(item => <option key={item.name} value={item.name}>{item.name}{item.name === page.default_branch ? ' (repository default)' : ''}</option>)}
      </select></label>}
    </div>
    {!repositories.length && <p>Connect and verify a repository in the Product profile to choose its scan branch.</p>}
    {current.error && <p role="alert">{current.error}</p>}
    {registeredRevision && branch && <button type="button" disabled={disabled} onClick={() => {
      onChange(undefined, true); onReadyChange(true); setState({ key: requestKey, loading: false, error: '' });
    }}>Use registered revision</button>}
    {unavailable && <p role="alert">The saved branch is unavailable. Choose an existing branch before saving new scan settings.</p>}
    {selected && !registeredRevision && <button type="button" disabled={disabled || current.loading} onClick={() => setReload(count => count + 1)}>Reload branches</button>}
    {page?.next_page && <button type="button" disabled={disabled || current.loading} onClick={() => void more()}>Load more branches</button>}
    {registeredRevision ? <p>Uses the registered Product revision <code>{selected?.record_revision}</code>. Refresh the Product source to select newer code. Branch selection is currently available for GitHub sources.</p>
      : <p>New scans capture this branch’s current commit.{capability === 'vulnerability_remediation' && ' Repairs target the same branch.'} Save setup to apply this choice; existing scans keep their recorded source.</p>}
  </fieldset>;
}
