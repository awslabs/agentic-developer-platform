import SecuritySetupAgent from './SecuritySetupAgent';
import SecurityContinuumFields from "./SecurityContinuumFields";
import SecurityContinuumBranch from './SecurityContinuumBranch';
import { securityCapabilityName } from './SecurityPresentation';
import L5OwnerConsent from './L5OwnerConsent';
import { useCallback, useEffect, useRef, useState, useId, type FormEvent, type ReactNode } from 'react';
import SecurityEvidencePanel from './SecurityEvidencePanel';
import SecurityLimits, { limitsDraft, parseLimits } from './SecurityLimits';
import SecurityProfileRefresh from './SecurityProfileRefresh';
import SourceCapturePreflight from './SourceCapturePreflight';
import { ServiceSection, ServiceDisclosure } from './L5ServiceJourney';
import DevOpsSetupPanel from './DevOpsSetupPanel';
import SecurityRuns, { type SecurityOperationSections } from './SecurityRuns';
import useProductSourceLabels, { ProductSourceNameContext } from './useProductSourceLabels';
import './securitySetup.css';
import type { RecordReference } from '@/services/products';
import { isSecurityCapability, securityCapabilityReady } from '@/services/securityCapabilityReadiness';
import { getSecurityConfiguration, getSecurityOptions, listSecurityBindings, saveSecurityConfiguration, securityReadinessSummary, matchesSecurityScope, type SecurityBinding, type SecurityConfiguration as Configuration, type SecurityOptions, type Versioned } from '@/services/l5Services';

interface Props { bindingsPanel?: ReactNode; assessmentsPanel?: ReactNode; resultsPanel?: ReactNode | ((operations: SecurityOperationSections) => ReactNode); productId: string; projectId: string; tenantId?: string; onRead?: (configuration: Versioned<Configuration> | null, options: SecurityOptions | null) => void; onAccessDenied?: () => void }

type Capability = SecurityOptions['capabilities'][number];
const referenceKey = (ref?: RecordReference) => ref ? JSON.stringify([ref.tenant_id, ref.project_id, ref.source_connection_id, ref.record_type, ref.record_id, ref.record_revision]) : '';
const sameReferences = (left: RecordReference[], right: RecordReference[]) =>
  JSON.stringify(left.map(referenceKey).sort()) === JSON.stringify(right.map(referenceKey).sort());

const failure = (error: unknown) => {
  if (typeof error === 'object' && error !== null && 'status' in error) {
    if (error.status === 412) return 'This configuration changed elsewhere. Refresh it before making another edit.';
    if (error.status === 403 || error.status === 404) return 'Security information is unavailable for this workspace.';
  }
  return 'The Security configuration request could not be confirmed.';
};

type ScheduleRow = { triggerId: string; enabled: boolean; time: string; binding: string; sources: string[] };

const assessmentCapabilities: Capability[] = ['vulnerability_remediation', 'threat_model', 'code_review'];
type ManualRow = { triggerId: string; enabled: boolean; binding: string; sources: string[] };
const emptyManual = (): ManualRow => ({ triggerId: '', enabled: false, binding: '', sources: [] });
// Excerpts checked against the linked AWS guides on 2026-11-26.
const capabilityDescriptions: Record<Capability, { quote: string; url: string; scope: string }> = {
  vulnerability_remediation: {
    quote: 'AWS Continuum finds, validates, and remediates first-party code vulnerabilities across your repositories and uploaded code.',
    url: 'https://docs.aws.amazon.com/continuum/latest/userguide/what-is-continuum.html',
    scope: 'In ADP: scan your repository, collect findings and proposed fixes, then use one developer Task to repair and deliver a PR or MR.',
  },
  threat_model: {
    quote: 'Create threat models in the AWS Security Agent web application to analyze your application’s architecture and identify security threats.',
    url: 'https://docs.aws.amazon.com/securityagent/latest/userguide/perform-threat-model.html',
    scope: 'In ADP: assess a Product architecture document and review the resulting threats and recommendations.',
  },
  code_review: {
    quote: 'Code review analyzes your source code for security vulnerabilities and compliance with your organization’s custom security requirements.',
    url: 'https://docs.aws.amazon.com/securityagent/latest/userguide/enable-code-review-scan.html',
    scope: 'In ADP: scan code and review findings. Custom requirement packs and native pull-request review comments are not configured here.',
  },
};
const scheduleCapabilities: Capability[] = [...assessmentCapabilities];
const emptySchedule = (): ScheduleRow => ({ triggerId: '', enabled: false, time: '', binding: '', sources: [] });
// Schedules are plain daily UTC cron expressions; the saved trigger identity never changes.
const utcTimeOf = (expression?: string) => {
  const parts = (expression ?? '').trim().split(/\s+/);
  return parts.length === 5 && /^[0-9]{1,2}$/.test(parts[0]) && /^[0-9]{1,2}$/.test(parts[1])
    && parts.slice(2).join(' ') === '* * *' && Number(parts[0]) < 60 && Number(parts[1]) < 24
    ? `${parts[1].padStart(2, '0')}:${parts[0].padStart(2, '0')}` : '';
};
const cronOf = (time: string) => {
  const match = /^([01][0-9]|2[0-3]):([0-5][0-9])$/.exec(time.trim());
  return match ? `${Number(match[2])} ${Number(match[1])} * * *` : '';
};

export default function SecurityConfiguration({ productId, projectId, tenantId, onRead, onAccessDenied, bindingsPanel, assessmentsPanel, resultsPanel }: Props) {
  const [panel, setPanel] = useState<'workspace' | 'access' | 'advanced' | 'profile' | null>(null);
  const formId = `security-configuration-${useId()}`;
  const [options, setOptions] = useState<SecurityOptions | null>(null);
  const hadConfiguration = useRef(false);
  const [configuration, setConfiguration] = useState<Versioned<Configuration> | null>(null);
  const [capabilities, setCapabilities] = useState<Capability[]>([]);
  const [manuals, setManuals] = useState<Record<string, ManualRow>>({});
  const [editedCapabilities, setEditedCapabilities] = useState<Set<Capability>>(new Set());
  const [manualEdits, setManualEdits] = useState<Set<Capability>>(new Set());
  const [scheduleEdits, setScheduleEdits] = useState<Set<Capability>>(new Set());
  const [branchEdits, setBranchEdits] = useState<Set<Capability>>(new Set());
  const [cardErrors, setCardErrors] = useState<Record<string, string>>({});
  const [connection, setConnection] = useState('');
  const [region, setRegion] = useState('');
  const [continuum, setContinuum] = useState<Configuration['settings']['continuum']>();
  const [autoRescan, setAutoRescan] = useState(false);
  const [autoRemediate, setAutoRemediate] = useState(false);
  const [deliveryMode, setDeliveryMode] = useState<'pull_request' | 'auto_merge'>('pull_request');
  const [codeReviewBranch, setCodeReviewBranch] = useState<RecordReference>();
  const [codeReviewBranchReady, setCodeReviewBranchReady] = useState(false);
  const [continuumBranch, setContinuumBranch] = useState<RecordReference>();
  const [continuumBranchReady, setContinuumBranchReady] = useState(false);
  const [sources, setSources] = useState<string[]>([]);
  const [sourceSelectionTouched, setSourceSelectionTouched] = useState(false);
  const [overrideReason, setOverrideReason] = useState('');
  const [bindings, setBindings] = useState<SecurityBinding[]>([]);
  const [schedules, setSchedules] = useState<Record<string, ScheduleRow>>({});
  const [pollInterval, setPollInterval] = useState(600);
  const [pollGrace, setPollGrace] = useState(300);
  const [stallAfter, setStallAfter] = useState('');
  const [visibility, setVisibility] = useState<'only_me' | 'product_team'>('only_me');
  const [enabled, setEnabled] = useState(false);
  const [limits, setLimits] = useState(limitsDraft());
  const [limitsTouched, setLimitsTouched] = useState(false);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [conflicted, setConflicted] = useState(false);
  const [needFreshEdit, setNeedFreshEdit] = useState(false);
  const [editedSinceRefresh, setEditedSinceRefresh] = useState(false);
  const [evidenceChallenge, setEvidenceChallenge] = useState<string | undefined>();
  const [evidenceReceipt, setEvidenceReceipt] = useState<string | undefined>();
  const [evidenceUncertain, setEvidenceUncertain] = useState(false);
  const generation = useRef(0);

  const load = useCallback(async () => {
    const request = ++generation.current;
    setBusy(true);
    setError('');
    try {
      const choices = await getSecurityOptions(productId, projectId);
      let current: Versioned<Configuration> | null = null;
      try {
        current = await getSecurityConfiguration(productId, projectId);
      } catch (readError) {
        if (!(typeof readError === 'object' && readError !== null && 'status' in readError && readError.status === 404 && !hadConfiguration.current)) throw readError;
      }
      if (current && (!matchesSecurityScope(current.value.scope, current.value.scope, productId, projectId)
        || (tenantId && current.value.scope.tenant_id !== tenantId)
        || (current.value.settings.profile_ref && (current.value.settings.profile_ref.tenant_id !== current.value.scope.tenant_id
          || current.value.settings.profile_ref.project_id !== projectId || current.value.settings.profile_ref.record_type !== 'product'
          || current.value.settings.profile_ref.record_id !== productId)))) throw { status: 403 };
      if ([...choices.connections, ...choices.sources].some(source => (tenantId ?? current?.value.scope.tenant_id) && source.tenant_id !== (tenantId ?? current?.value.scope.tenant_id)
        || source.project_id !== projectId)) throw { status: 403 };
      const bindingPage = current ? await listSecurityBindings(productId, projectId) : { items: [] };
      if (request !== generation.current) return;
      if (bindingPage.items.some(binding => !matchesSecurityScope(binding.scope, current?.value.scope, productId, projectId))) throw { status: 403 };
      if (current) hadConfiguration.current = true;
      setOptions({ ...choices, capabilities: choices.capabilities.filter(isSecurityCapability) });
      setConfiguration(current);
      onRead?.(current, choices);
      const readyBindings = bindingPage.items.filter(item => item.state === 'ready' && item.configuration_id === current?.value.configuration_id);
      setManuals(Object.fromEntries(assessmentCapabilities.map(capability => {
        const manual = current?.value.settings.triggers.find(item => item.kind === 'manual' && item.capability === capability);
        const schedule = current?.value.settings.triggers.find(item => item.kind === 'schedule' && item.capability === capability);
        const selector = capability === 'code_review' ? current?.value.settings.code_review_branch_selector
          : capability === 'vulnerability_remediation' ? current?.value.settings.continuum_branch_selector : undefined;
        const candidates = choices.sources.map((source, index) => ({ source, index: String(index) }))
          .filter(({ source }) => source.record_type === (capability === 'threat_model' ? 'document' : 'repository_commit'));
        const selected = selector ? candidates.filter(({ source }) => source.source_connection_id === selector.source_connection_id && source.record_id === selector.record_id)
          : candidates.filter(({ source }) => (manual?.source_refs ?? schedule?.source_refs ?? current?.value.settings.source_refs ?? []).some(ref => referenceKey(ref) === referenceKey(source)));
        return [capability, { triggerId: manual?.trigger_id ?? '', enabled: manual?.enabled ?? false,
          binding: manual?.binding_id || schedule?.binding_id || (readyBindings.length === 1 ? readyBindings[0].binding_id : ''),
          sources: selected.length ? selected.map(item => item.index) : candidates.length === 1 ? [candidates[0].index] : [] }];
      })));
      setEditedCapabilities(new Set()); setManualEdits(new Set()); setScheduleEdits(new Set()); setBranchEdits(new Set()); setCardErrors({});
      const scheduled = current?.value.settings.triggers.filter(item => item.kind === 'schedule') ?? [];
      setSchedules(Object.fromEntries(scheduleCapabilities.map(capability => {
        const trigger = scheduled.find(item => item.capability === capability);
        return [capability, trigger ? {
          triggerId: trigger.trigger_id, enabled: trigger.enabled, time: utcTimeOf(trigger.schedule),
          binding: trigger.binding_id ?? '',
          sources: choices.sources.flatMap((source, index) => trigger.source_refs.some(item => referenceKey(item) === referenceKey(source)) ? [String(index)] : []),
        } : emptySchedule()];
      })));
      setPollInterval(current?.value.settings.monitoring?.poll_interval_seconds ?? 600);
      setPollGrace(current?.value.settings.monitoring?.poll_grace_seconds ?? 300);
      setStallAfter(String(current?.value.settings.monitoring?.stall_after_seconds ?? ''));
      setBindings(bindingPage.items);
      setSources(choices.sources.flatMap((source, index) => current?.value.settings.source_refs.some(item => referenceKey(item) === referenceKey(source)) ? [String(index)] : []));
      setOverrideReason('');
      setSourceSelectionTouched(false);
      setCapabilities((current?.value.settings.capabilities ?? []).filter(isSecurityCapability));
      const selectedConnection = current?.value.settings.connection_ref;
      setConnection(selectedConnection ? String(choices.connections.findIndex(item => referenceKey(item) === referenceKey(selectedConnection))) : choices.connections.length === 1 ? '0' : '');
      setRegion(current?.value.settings.region ?? (choices.regions.length === 1 ? choices.regions[0] : ''));
      setContinuum(current?.value.settings.continuum);
      setAutoRescan(current?.value.settings.continuum_auto_rescan === true);
      setAutoRemediate(current?.value.settings.continuum_auto_remediate === true);
      setDeliveryMode(current?.value.settings.continuum_delivery_mode ?? 'pull_request');
      setContinuumBranch(current?.value.settings.continuum_branch_selector);
      setCodeReviewBranch(current?.value.settings.code_review_branch_selector);
      setVisibility(current?.value.settings.visibility ?? 'only_me');
      setEnabled(current?.value.settings.enabled ?? false);
      setLimits(limitsDraft(current?.value.settings.limits));
      setLimitsTouched(false);
      setMessage('');
      setConflicted(false);
      setEditedSinceRefresh(false);
    } catch (readError) {
      if (request !== generation.current) return;
      setConflicted(true);
      setOptions(null);
      setConfiguration(null);
      setBindings([]);
      onRead?.(null, null);
      setError(failure(readError));
      if (typeof readError === 'object' && readError !== null && 'status' in readError && (readError.status === 403 || readError.status === 404)) onAccessDenied?.();
    } finally {
      if (request === generation.current) setBusy(false);
    }
  }, [productId, projectId, tenantId, onRead, onAccessDenied]);

  useEffect(() => {
    setEvidenceChallenge(undefined);
    setEvidenceReceipt(undefined);
    setEvidenceUncertain(false);
    void load();
    return () => { generation.current += 1; };
  }, [load]);

  const { sourceName, accountName } = useProductSourceLabels(productId, projectId, tenantId ?? configuration?.value.scope.tenant_id,
    [...(options?.connections ?? []), ...(options?.sources ?? [])], options);

  const handleEvidenceReconciled = useCallback(() => { setEvidenceUncertain(false); void load(); }, [load]);
  const handleEvidenceChallenge = useCallback<Parameters<typeof SecurityEvidencePanel>[0]['onChallenge']>(challenge => {
    setEvidenceChallenge(challenge?.id); setEvidenceReceipt(challenge?.receipt);
    if (challenge?.id && challenge.id !== evidenceChallenge) setEvidenceUncertain(false);
    if (challenge) { setRegion(challenge.region); setOverrideReason(challenge.reason); setEditedSinceRefresh(true); }
  }, [evidenceChallenge]);

  const selectedBranchReady = [...branchEdits].every(capability => !capabilities.includes(capability)
    || (capability === 'code_review' ? codeReviewBranchReady : continuumBranchReady)
    || Boolean(!enabled && configuration && referenceKey(capability === 'code_review' ? codeReviewBranch : continuumBranch)
      === referenceKey(capability === 'code_review' ? configuration.value.settings.code_review_branch_selector : configuration.value.settings.continuum_branch_selector)));

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!options || busy || evidenceUncertain || !capabilities.length || conflicted || (needFreshEdit && !editedSinceRefresh)
      || !selectedBranchReady) return;
    const previous = configuration?.value.settings;
    let selectedLimits;
    try {
      selectedLimits = limitsTouched ? parseLimits(limits, tenantId ?? configuration?.value.scope.tenant_id ?? '', projectId) : undefined;
      if (selectedLimits && stallAfter.trim() && Number(stallAfter) > selectedLimits.deadline_seconds) throw new Error('Stall detection must not exceed the run deadline.');
    } catch (cause) { setError(cause instanceof Error ? cause.message : 'Review the assessment limits.'); return; }
    const chosenConnection = connection !== '' ? options.connections[Number(connection)] : undefined;
    const chosenSources = sources.map(index => options.sources[Number(index)]).filter(item => item !== undefined);
    const changedFields = {
      ...(chosenConnection && referenceKey(chosenConnection) !== referenceKey(previous?.connection_ref) ? { connection_ref: chosenConnection } : {}),
      ...(region.trim() && region.trim() !== previous?.region ? { region: region.trim() } : {}),
      ...(sourceSelectionTouched && !sameReferences(chosenSources, previous?.source_refs ?? []) ? { source_refs: chosenSources } : {}),
    };
    const configuredSources = 'source_refs' in changedFields ? chosenSources : previous?.source_refs ?? chosenSources;
    const manualRows = assessmentCapabilities.map(capability => ({ capability, row: manuals[capability] ?? emptyManual() }));
    const scheduleRows = scheduleCapabilities.map(capability => ({ capability, row: schedules[capability] ?? emptySchedule() }));
    const errors: Record<string, string> = {};
    const validInputs = (capability: Capability, row: ManualRow | ScheduleRow) => row.sources.length > 0
      && row.sources.every(index => {
        const item = options.sources[Number(index)];
        return item && configuredSources.some(source => referenceKey(source) === referenceKey(item))
          && item.record_type === (capability === 'threat_model' ? 'document' : 'repository_commit');
      }) && bindings.some(binding => binding.binding_id === row.binding && binding.state === 'ready'
        && binding.configuration_id === configuration?.value.configuration_id);
    for (const { capability, row } of manualRows) {
      if (manualEdits.has(capability) && row.enabled && capabilities.includes(capability) && !validInputs(capability, row))
        errors[capability] = 'Select a verified workspace and a Product source for on-demand assessments.';
    }
    for (const { capability, row } of scheduleRows) {
      if (scheduleEdits.has(capability) && row.enabled && (!capabilities.includes(capability) || !cronOf(row.time) || !validInputs(capability, row)))
        errors[capability] = 'A daily schedule needs a UTC time, a verified workspace and a selected Product source.';
    }
    setCardErrors(errors);
    if (Object.keys(errors).length) { setError('Review the highlighted capability settings.'); return; }
    if (configuration && Object.keys(changedFields).length && !overrideReason.trim()) {
      setError('Add a short reason for changing the AWS account, region or Product inputs, then save again.');
      return;
    }
    setBusy(true);
    const request = generation.current;
    onRead?.(null, null);
    setError('');
    setMessage('');
    try {
      const overrides = (previous?.overrides ?? []).filter(item => !(item.field in changedFields));
      for (const [field, value] of Object.entries(changedFields)) overrides.push({ field, reason: overrideReason.trim() || 'Selected Product defaults for Security setup.', value });
      const triggers = [...(previous?.triggers ?? [])];
      const manualIds: Record<string, string> = {};
      for (const { capability, row } of manualRows) {
        if (!manualEdits.has(capability)) continue;
        const existing = previous?.triggers.find(item => item.kind === 'manual' && item.capability === capability && item.trigger_id === row.triggerId);
        if (!row.enabled && !existing) continue;
        const triggerId = existing?.trigger_id || row.triggerId || crypto.randomUUID();
        const index = triggers.findIndex(item => item.trigger_id === triggerId);
        const trigger = row.enabled && capabilities.includes(capability)
          ? { ...existing, trigger_id: triggerId, kind: 'manual', enabled: true, capability,
            binding_id: row.binding, source_refs: row.sources.map(index => options.sources[Number(index)]), debounce_seconds: existing?.debounce_seconds ?? 0 }
          : { ...existing!, enabled: false };
        if (index >= 0) triggers[index] = trigger; else triggers.push(trigger);
        manualIds[capability] = triggerId;
      }
      const scheduleIds: Record<string, string> = {};
      for (const { capability, row } of scheduleRows) {
        if (!scheduleEdits.has(capability)) continue;
        const existing = (previous?.triggers ?? []).find(item => item.kind === 'schedule' && item.capability === capability);
        if (!row.enabled && !existing) continue;
        // Disabling keeps the original trigger identity, schedule and pinned
        // scope so retained receipts stay readable and re-enabling is explicit.
        const identifier = existing?.trigger_id || row.triggerId || crypto.randomUUID();
        const replaced = triggers.findIndex(item => item.trigger_id === identifier);
        if (replaced >= 0) triggers.splice(replaced, 1);
        triggers.push(row.enabled
          ? { trigger_id: identifier, kind: 'schedule', enabled: true, capability, binding_id: row.binding,
            source_refs: row.sources.map(index => options.sources[Number(index)]).filter(item => item !== undefined),
            debounce_seconds: 0, schedule: cronOf(row.time) }
          : { ...(existing ?? {}), trigger_id: identifier, kind: 'schedule', enabled: false, capability,
            source_refs: existing?.source_refs ?? [], debounce_seconds: existing?.debounce_seconds ?? 0 });
        scheduleIds[capability] = identifier;
      }
      const removedCapabilities = new Set<string>((previous?.capabilities ?? []).filter(item => isSecurityCapability(item) && !capabilities.includes(item)));
      const saved = await saveSecurityConfiguration(productId, projectId, {
        capabilities, enabled, visibility,
        continuum_auto_rescan: autoRescan,
        continuum_auto_remediate: autoRemediate,
        continuum_delivery_mode: deliveryMode,
        ...(branchEdits.has('vulnerability_remediation') ? { continuum_branch_selector: continuumBranch ?? null } : {}),
        ...(branchEdits.has('code_review') ? { code_review_branch_selector: codeReviewBranch ?? null } : {}),
        ...(continuum ? { continuum } : {}),
        exclusions: previous?.exclusions ?? [],
        overrides,
        triggers: triggers.map(trigger => (trigger.kind === 'manual' || trigger.kind === 'schedule') && trigger.capability && removedCapabilities.has(trigger.capability)
          ? { ...trigger, enabled: false } : trigger),
        monitoring: { poll_interval_seconds: pollInterval, poll_grace_seconds: pollGrace,
          ...(stallAfter.trim() ? { stall_after_seconds: Number(stallAfter) } : {}) },
        ...('source_refs' in changedFields ? { source_refs: chosenSources } : {}),
        ...(chosenConnection ? { connection_ref: chosenConnection } : {}),
        ...(region.trim() ? { region: region.trim() } : {}),
        ...(selectedLimits ? { limits: selectedLimits } : {}),

      }, configuration?.etag, evidenceReceipt, evidenceChallenge);
      if (request !== generation.current) return;
      if (!matchesSecurityScope(saved.value.scope, configuration?.value.scope ?? saved.value.scope, productId, projectId)
        || (tenantId && saved.value.scope.tenant_id !== tenantId)) throw { status: 403 };
      hadConfiguration.current = true;
      setConfiguration(saved);
      // A first save can inherit Product inputs and AWS settings server-side.
      // Show that authoritative setup immediately, including normalized values.
      setConnection(saved.value.settings.connection_ref ? String(options.connections.findIndex(item => referenceKey(item) === referenceKey(saved.value.settings.connection_ref))) : '');
      setRegion(saved.value.settings.region ?? '');
      setSources(options.sources.flatMap((source, index) => saved.value.settings.source_refs.some(item => referenceKey(item) === referenceKey(source)) ? [String(index)] : []));
      setCapabilities(saved.value.settings.capabilities.filter(isSecurityCapability));
      setContinuum(saved.value.settings.continuum);
      setAutoRescan(saved.value.settings.continuum_auto_rescan === true);
      setAutoRemediate(saved.value.settings.continuum_auto_remediate === true);
      setDeliveryMode(saved.value.settings.continuum_delivery_mode ?? 'pull_request');
      setContinuumBranch(saved.value.settings.continuum_branch_selector);
      setCodeReviewBranch(saved.value.settings.code_review_branch_selector);
      setEnabled(saved.value.settings.enabled);
      setVisibility(saved.value.settings.visibility);
      setLimits(limitsDraft(saved.value.settings.limits));
      setEvidenceChallenge(undefined);
      setEvidenceReceipt(undefined);
      setManuals(current => Object.fromEntries(assessmentCapabilities.map(capability => [capability, {
        ...(current[capability] ?? emptyManual()), triggerId: manualIds[capability] ?? current[capability]?.triggerId ?? '',
      }])));
      setEditedCapabilities(new Set()); setManualEdits(new Set()); setScheduleEdits(new Set()); setBranchEdits(new Set()); setCardErrors({});
      setSchedules(current => Object.fromEntries(scheduleCapabilities.map(capability => [capability, {
        ...(current[capability] ?? emptySchedule()),
        triggerId: scheduleIds[capability] ?? current[capability]?.triggerId ?? '',
      }])));
      onRead?.(saved, options);
      setOverrideReason('');
      setSourceSelectionTouched(false);
      setNeedFreshEdit(false);
      setEditedSinceRefresh(false);
      setLimitsTouched(false);
      setMessage(saved.value.settings.enabled
        ? bindings.some(item => item.configuration_id === saved.value.configuration_id && item.state === 'ready')
          ? 'Security setup saved. Approve access or start a run from its capability card.'
          : 'Security setup saved. Approve workspace access, then connect a Security workspace to continue.'
        : 'Security setup saved. Security remains disabled.');
    } catch (saveError) {
      if (request !== generation.current) return;
      if (typeof saveError === 'object' && saveError !== null && 'status' in saveError && saveError.status === 412) {
        setConflicted(true);
        setNeedFreshEdit(true);
        setEditedSinceRefresh(false);
        onRead?.(null, null);
      }
      if (evidenceChallenge) {
        setEvidenceUncertain(true);
        setError('The acceptance save may have completed. Read request status and use Reconcile original save before continuing. Do not save again.');
      } else {
        setConflicted(true);
        onRead?.(null, null);
        setError(`${failure(saveError)} Reload Security configuration and review the saved revision before another change.`);
      }
      if (typeof saveError === 'object' && saveError !== null && 'status' in saveError && (saveError.status === 403 || saveError.status === 404)) onAccessDenied?.();
    } finally {
      if (request === generation.current) setBusy(false);
    }
  }

  const markEdited = (event: FormEvent<HTMLElement>) => {
    if (event.target instanceof Element && event.target.closest('[data-security-setup-agent]')) return;
    if (event.target instanceof Element && event.target.closest('.run-access, .security-setup-diagnostics')) return;
    if (!(event.target instanceof HTMLInputElement && event.target.name === 'override-reason')) setEditedSinceRefresh(true);
  };
  const editingLocked = busy || conflicted || evidenceUncertain;
  const previous = configuration?.value.settings;
  const selectedConnection = connection !== '' ? options?.connections[Number(connection)] : undefined;
  const selectedSources = sources.map(index => options?.sources[Number(index)]).filter((item): item is RecordReference => Boolean(item));
  const needsReason = Boolean(selectedConnection && referenceKey(selectedConnection) !== referenceKey(previous?.connection_ref)
    || region.trim() && region.trim() !== previous?.region
    || sourceSelectionTouched && !sameReferences(selectedSources, previous?.source_refs ?? []));
  const savedBindings = bindings.filter(item => item.configuration_id === configuration?.value.configuration_id && item.state === 'ready');
  const savedBinding = savedBindings.length === 1 ? savedBindings[0] : null;
  const origin = (field: string) => previous?.overrides.some(item => item.field === field) ? 'Chosen for Security'
    : configuration?.value.inherited_fields.includes(field) ? 'From Product profile' : 'Saved for Security';
  const profileUrl = `/products/${encodeURIComponent(productId)}/projects/${encodeURIComponent(projectId)}`;
  const saveDisabled = editingLocked || !capabilities.length || (needFreshEdit && !editedSinceRefresh)
    || !selectedBranchReady;
  function editCapability(capability: Capability) {
    setEditedCapabilities(current => new Set([...current, capability]));
    setEditedSinceRefresh(true);
    setCardErrors(current => ({ ...current, [capability]: '' }));
  }
  function chooseInputs(capability: Capability, selected: string[], frequency?: 'once' | 'daily') {
    editCapability(capability);
    setManualEdits(current => new Set([...current, capability]));
    const row = manuals[capability] ?? emptyManual();
    const binding = row.binding || savedBinding?.binding_id || '';
    setManuals(current => ({ ...current, [capability]: { ...row, binding, sources: selected,
      enabled: capabilities.includes(capability) && Boolean(binding && selected.length) } }));
    // Before workspace creation there is no bound trigger to retain the
    // document choice. Threat modeling is the only document consumer, so save
    // its selection in source_refs while preserving every repository source.
    const replaceUnboundDocuments = capability === 'threat_model' && !binding;
    if (replaceUnboundDocuments || selected.some(index => !sources.includes(index))) {
      setSources(current => [...new Set([...(replaceUnboundDocuments
        ? current.filter(index => options?.sources[Number(index)]?.record_type !== 'document') : current), ...selected])]);
      setSourceSelectionTouched(true);
      setOverrideReason(current => current || 'Selected capability inputs in Security setup.');
    }
    if (frequency || schedules[capability]?.enabled) setScheduleEdits(current => new Set([...current, capability]));
    if (frequency || schedules[capability]?.enabled) setSchedules(current => ({ ...current, [capability]: {
      ...(current[capability] ?? emptySchedule()), enabled: frequency ? frequency === 'daily' : true,
      time: current[capability]?.time || '09:00', binding: current[capability]?.binding || binding, sources: selected,
    } }));
  }
  function toggleCapability(capability: Capability, checked: boolean) {
    editCapability(capability);
    setCapabilities(current => checked ? [...current.filter(item => item !== capability), capability] : current.filter(item => item !== capability));
    if (checked && capability !== 'threat_model' && !previous?.capabilities.includes(capability))
      setBranchEdits(current => new Set([...current, capability]));
    if (!checked) {
      setManuals(current => ({ ...current, [capability]: { ...(current[capability] ?? emptyManual()), enabled: false } }));
      setSchedules(current => ({ ...current, [capability]: { ...(current[capability] ?? emptySchedule()), enabled: false } }));
    }
  }
  return <ProductSourceNameContext.Provider value={sourceName}><SecurityRuns productId={productId} projectId={projectId} configuration={configuration} onAccessDenied={onAccessDenied}>{operations => <section aria-label="Security configuration" className="security-workspace space-y-5">
      {operations?.status}
      {error && <p role="alert">{error}</p>}
      {message && <p role="status">{message}</p>}
      {needFreshEdit && !conflicted && !editedSinceRefresh && <p role="status">Latest configuration loaded. Review it and make a new edit before saving; the stale changes were not replayed.</p>}

    <ServiceSection service="security" step="setup" description="Connect AWS once, then configure each Security capability below.">
      <div className="security-setup-intro">
        <p>{editedSinceRefresh ? 'You have unsaved changes. Save setup before starting a run.'
          : !configuration ? 'Review the shared AWS setup, then enable the capabilities you want to use.'
            : !previous?.enabled ? 'Security is disabled. Enable it below and save when you are ready; ADP checks workspace access before running.'
              : !savedBindings.length ? 'Your choices are saved. Connect a Security workspace to finish setup.'
                : 'Start a run from its capability card below. Follow live progress and previous runs in Results.'}</p>
        <button type="button" className="product-text-button" onClick={() => void load()} disabled={busy || operations.busy}>Reload setup</button>
      </div>
      {busy && !options && <p role="status">Loading Security setup…</p>}
      {options && <form id={formId} onSubmit={event => void save(event)} onChangeCapture={markEdited}
        onInvalidCapture={event => { if (event.target instanceof Element) { let parent = event.target.parentElement; while (parent) { if (parent instanceof HTMLDetailsElement) parent.open = true; parent = parent.parentElement; } if (event.target.closest('dialog')) setPanel('advanced'); } }}>
        <fieldset disabled={editingLocked || operations.busy} className="security-setup-steps">
          <label className="security-enable"><input type="checkbox" checked={enabled} onChange={event => setEnabled(event.target.checked)} /> Enable Security for this Product</label>
          {!enabled && <p className="security-note">Security is disabled. Saved schedules and run settings are retained; assessments require Security to be enabled and access approved.</p>}
          <section className="blueprint-card security-setup-step security-shared-setup" aria-labelledby="security-location-title">
            <header><div><h3 id="security-location-title">Shared AWS setup</h3><p>The account and region below apply to all Security capabilities.</p></div></header>
            <div className="security-form-grid">
              <label>AWS account<select aria-label="AWS account" value={connection} onChange={event => { setConnection(event.target.value); setOverrideReason(current => current || 'Selected the AWS target in Security setup.'); }}>
                <option value="">Choose an AWS account</option>
                {options.connections.map((item, index) => <option key={referenceKey(item)} value={index}>{accountName(item)}</option>)}
              </select><small>{previous?.connection_ref ? origin('connection_ref') : options.connections.length === 1 ? 'From Product profile' : 'Choose from Product connections.'}</small></label>
              <label>AWS region{options.regions.length ? <select aria-label="AWS region" value={region} onChange={event => { setRegion(event.target.value); setOverrideReason(current => current || 'Selected the AWS target in Security setup.'); }}>
                <option value="">Choose an AWS region</option>{options.regions.map(item => <option key={item} value={item}>{item}</option>)}
                </select> : <input aria-label="AWS region" value={region} onChange={event => { setRegion(event.target.value); setOverrideReason(current => current || 'Selected the AWS target in Security setup.'); }} placeholder="For example, us-east-1" />}<small>{previous?.region ? origin('region') : options.regions.length === 1 ? 'From Product profile' : 'Use the region for your Security workspace.'}</small></label>
            </div>
            {!options.connections.length && <p className="security-missing-input">No AWS account is available. Connect an AWS account in the Product profile before connecting the Security workspace.</p>}
            <div className="security-workspace-connection"><div><strong>Security workspace</strong><p>{savedBindings.length ? 'An existing workspace is saved. ADP uses it for assessments.' : 'Save your choices, approve access, then create or connect a workspace.'}</p></div>
              <button type="button" disabled={!configuration || editingLocked || editedSinceRefresh} onClick={() => setPanel('workspace')}>{savedBindings.length ? 'Manage workspace' : 'Connect workspace'}</button>
              {!savedBinding && <button type="button" disabled={!configuration || editingLocked || editedSinceRefresh} onClick={() => setPanel('access')}>Approve workspace access</button>}
              {configuration && savedBinding && previous?.enabled && operations && <button type="button" disabled={editingLocked || editedSinceRefresh || operations.blocked}
                onClick={() => operations.approve(savedBinding.binding_id, () => void load())}>Review shared run access</button>}
            </div>

          </section>
          <div className="security-capability-cards" aria-label="Security capabilities">
            {assessmentCapabilities.map(capability => {
              const available = options.capabilities.includes(capability);
              const selected = capabilities.includes(capability);
              const inputs = manuals[capability] ?? emptyManual();
              const schedule = schedules[capability] ?? emptySchedule();
              const branch = capability === 'code_review' ? codeReviewBranch : capability === 'vulnerability_remediation' ? continuumBranch : undefined;
              const input = inputs.sources.length === 1 ? options.sources[Number(inputs.sources[0])] : undefined;
              const workspace = savedBindings.find(item => item.binding_id === inputs.binding);
              const saved = previous?.capabilities.includes(capability);
              const complete = selected && Boolean(selectedConnection && region && inputs.sources.length
                && (capability !== 'vulnerability_remediation' || continuum?.integration_ref.record_id && continuum?.source_bucket));
              const ready = complete && enabled && !editedSinceRefresh && !configuration?.value.gaps.length
                && workspace && securityCapabilityReady(workspace, capability);
              const savedBranch = capability === 'code_review' ? previous?.code_review_branch_selector
                : capability === 'vulnerability_remediation' ? previous?.continuum_branch_selector : undefined;
              const summaryBranch = branchEdits.has(capability) ? branch : savedBranch;
              const needsAccessApproval = configuration?.value.gaps.includes('execution_delegation');
              const needsAccessCheck = complete && enabled && saved && workspace
                && !configuration?.value.gaps.some(gap => gap !== 'execution_delegation') && !ready;
              const activeRun = operations?.activeRun(capability);
              const status = !available ? 'Unavailable' : !selected ? 'Not enabled' : editedCapabilities.has(capability) ? 'Unsaved changes'
                : !enabled ? 'Security disabled' : activeRun ? 'Running' : ready ? 'Ready' : needsAccessCheck ? needsAccessApproval ? 'Access approval needed' : 'Access check needed' : saved ? 'Needs attention' : 'Not configured';
              const attention = !selectedConnection || !region ? 'Select the shared AWS account and region.'
                : !inputs.sources.length ? capability === 'threat_model' ? 'Choose an architecture document.' : 'Choose a repository.'
                  : capability === 'vulnerability_remediation' && !continuum ? 'Select a Continuum source connection in this card.'
                    : !workspace ? 'Connect or select a Security workspace.'
                      : !enabled ? 'Enable Security for this Product to run assessments.'
                        : needsAccessApproval ? 'Setup is saved. Approve access below before running this capability.'
                          : configuration?.value.gaps.length ? 'Review the missing requirements in Advanced settings before running.'
                            : 'Setup is saved. Refresh access below to verify this capability before running.';
              const title = capability === 'vulnerability_remediation' ? 'Code vulnerabilities' : securityCapabilityName(capability);
              return <section key={capability} className="blueprint-card security-capability-card" aria-label={`${title} setup`}>
                <header className="security-capability-header">
                  <div><h3>{title}{capability === 'vulnerability_remediation' && <> <small>AWS Continuum</small></>}</h3></div>
                  <span className="security-capability-status" data-state={ready ? 'ready' : selected ? 'attention' : 'inactive'}>{status}</span>
                </header>
                <blockquote className="security-capability-description" cite={capabilityDescriptions[capability].url}>
                  <p>{capabilityDescriptions[capability].quote}</p>
                  <a href={capabilityDescriptions[capability].url} aria-label={`AWS documentation for ${title}`} target="_blank" rel="noopener noreferrer">AWS documentation ↗</a>
                </blockquote>
                <p className="security-capability-scope">{capabilityDescriptions[capability].scope}</p>
                <label className="security-capability-enable"><input type="checkbox" aria-label={`Enable ${title}`} checked={selected}
                  disabled={editingLocked || !available} onChange={event => toggleCapability(capability, event.target.checked)} /> Enable {title.toLowerCase()}</label>
                {!available && <p className="security-note">This capability is not available for this Product.</p>}
                <p className="security-capability-summary">{input ? sourceName(input) : inputs.sources.length > 1 ? `${inputs.sources.length} selected inputs` : 'Choose a Product source'}
                  {summaryBranch?.record_revision ? ` · ${summaryBranch.record_revision}` : input?.record_type === 'repository_commit' ? ` · Revision ${input.record_revision.slice(0, 12)}` : ''}
                  {' · '}{schedule.enabled ? `Daily at ${schedule.time} UTC` : 'On demand'}</p>
                {selected && !ready && !editedSinceRefresh && <p className="security-note">{attention}</p>}
                {cardErrors[capability] && <p role="alert" id={`${formId}-${capability}-error`}>{cardErrors[capability]}</p>}
                {available && <div className="security-capability-fields">
                  <fieldset disabled={editingLocked || !available || !selected}>
                    {capability === 'threat_model' ? <label>Architecture document <small>Required to run</small>
                      <select aria-label="Architecture input" aria-required="true" value={input ? inputs.sources[0] : ''}
                        onChange={event => chooseInputs(capability, event.target.value ? [event.target.value] : [])}>
                        <option value="">Choose a Product architecture document</option>
                        {options.sources.map((source, index) => ({ source, index })).filter(({ source }) => source.record_type === 'document')
                          .map(({ source, index }) => <option key={referenceKey(source)} value={index}>{sourceName(source)}</option>)}
                      </select><small>From Product profile. Add or update documents there.</small>
                    </label> : <SecurityContinuumBranch key={`${configuration?.etag ?? 'new'}:${capability}`} capability={capability}
                      productId={productId} projectId={projectId} sources={options.sources} value={branch ?? undefined} source={input}
                      registeredRevisionSources={options.registered_revision_sources} disabled={editingLocked || !selected} sourceName={sourceName}
                      onSourceChange={source => chooseInputs(capability, [String(options.sources.findIndex(ref => referenceKey(ref) === referenceKey(source)))])}
                      onReadyChange={capability === 'code_review' ? setCodeReviewBranchReady : setContinuumBranchReady}
                      onChange={(selector, userChoice) => {
                        if (capability === 'code_review') setCodeReviewBranch(selector); else setContinuumBranch(selector);
                        if (!userChoice) return;
                        setBranchEdits(current => new Set([...current, capability]));
                        editCapability(capability);
                        if (!selector) return;
                        const index = options.sources.findIndex(source => source.record_type === 'repository_commit'
                          && source.source_connection_id === selector.source_connection_id && source.record_id === selector.record_id);
                        if (index >= 0) chooseInputs(capability, [String(index)]);
                      }} />}
                    <div className="security-form-grid">
                      <label>Security workspace<select aria-label={`Workspace for ${capability}`} value={inputs.binding}
                        onChange={event => {
                          editCapability(capability);
                          setManualEdits(current => new Set([...current, capability])); setScheduleEdits(current => new Set([...current, capability]));
                          setManuals(current => ({ ...current, [capability]: { ...inputs, binding: event.target.value } }));
                          setSchedules(current => ({ ...current, [capability]: { ...schedule, binding: event.target.value } }));
                        }}><option value="">{savedBindings.length > 1 ? 'Choose a workspace' : 'Connect a workspace in shared setup'}</option>
                        {savedBindings.map(item => <option key={item.binding_id} value={item.binding_id}>Security connection · {item.binding_id.slice(0, 8)}</option>)}
                      </select></label>
                      <label>Run frequency<select aria-label={`Run frequency for ${title}`} value={schedule.enabled ? 'daily' : 'once'}
                        onChange={event => chooseInputs(capability, inputs.sources, event.target.value as 'once' | 'daily')}>
                        <option value="once">On demand</option><option value="daily">Daily schedule</option>
                      </select></label>
                      {schedule.enabled && <label>Daily time (UTC)<input type="time" aria-label={`Daily UTC time for ${capability}`} aria-invalid={Boolean(cardErrors[capability] && !cronOf(schedule.time))} aria-describedby={cardErrors[capability] ? `${formId}-${capability}-error` : undefined} value={schedule.time}
                        onChange={event => { editCapability(capability); setScheduleEdits(current => new Set([...current, capability])); setSchedules(current => ({ ...current, [capability]: { ...schedule, time: event.target.value } })); }} /></label>}
                    </div>
                    {schedule.enabled && <p className="security-note">Daily runs require current approved access. Review access in the shared setup section.</p>}
                    {capability === 'vulnerability_remediation' && <>
                      <SecurityContinuumFields value={continuum} connection={selectedConnection} onChange={setContinuum} />
                      <div className="security-capability-remediation">
                        <h4>Remediation</h4>
                        <label><input type="checkbox" checked={autoRemediate} onChange={event => setAutoRemediate(event.target.checked)} /> Automatically apply remediation after new Continuum scans</label>
                        <p>One ADP developer Task repairs the eligible findings. You can also start remediation from a result.</p>
                        <label>Repair delivery<select aria-label="Repair delivery" value={deliveryMode} onChange={event => setDeliveryMode(event.target.value as 'pull_request' | 'auto_merge')}>
                          <option value="pull_request">Create a PR / MR</option><option value="auto_merge">Automatically merge after CI</option>
                        </select></label>
                        <p>Automatic merge requires passing checks and repository approvals. Applies to new repairs.</p>
                        <div>
                          <label><input type="checkbox" checked={autoRescan} onChange={event => setAutoRescan(event.target.checked)} /> Run a Continuum verification rescan after each repair</label>
                          <p>Adds one paid scan of the repaired revision. Off by default.</p>
                        </div>
                      </div>
                    </>}
                    <details className="security-capability-advanced"><summary>Advanced {title.toLowerCase()} settings</summary>
                      <label><input type="checkbox" checked={inputs.enabled} onChange={event => {
                        editCapability(capability); setManualEdits(current => new Set([...current, capability])); setManuals(current => ({ ...current, [capability]: { ...inputs, enabled: event.target.checked } }));
                      }} /> Allow on-demand assessments</label>
                      <fieldset><legend>Selected {capability === 'threat_model' ? 'documents' : 'source revisions'}</legend>
                        {options.sources.map((source, index) => ({ source, index: String(index) })).filter(({ source }) => source.record_type === (capability === 'threat_model' ? 'document' : 'repository_commit'))
                          .map(({ source, index }) => <label key={referenceKey(source)}><input type="checkbox" checked={inputs.sources.includes(index)}
                            onChange={event => chooseInputs(capability, event.target.checked ? [...inputs.sources, index] : inputs.sources.filter(item => item !== index))} />{sourceName(source)} · {source.record_revision.slice(0, 12)}</label>)}
                      </fieldset>
                      <p>Workspace readiness: {workspace ? securityReadinessSummary(workspace.readiness) || 'Check access before running' : 'Select a verified workspace'}.</p>
                    </details>
                  </fieldset>
                </div>}
                {available && <div className="security-actions security-capability-actions">
                  {activeRun ? <button type="button" className="product-primary" onClick={() => operations?.viewRun(activeRun.run_id)}>View live run</button>
                    : needsAccessCheck && !editedSinceRefresh ? <button type="button" className="product-primary"
                      disabled={editingLocked || !operations || operations.blocked} onClick={() => operations?.approve(inputs.binding, () => void load())}>
                      {needsAccessApproval ? 'Approve access' : 'Refresh run access'}</button>
                    : <button type="button" className="product-primary" disabled={!ready || editingLocked || !operations || operations.blocked}
                      onClick={() => operations?.start(capability, inputs.binding)}>{operations?.busy ? 'Checking access…' : 'Run now'}</button>}
                  {selected && editedSinceRefresh && <span className="product-muted">Save setup to use these changes.</span>}
                </div>}
                {available && <div className="security-capability-agent" data-security-setup-agent>
                  <SecuritySetupAgent key={`${tenantId}:${productId}:${projectId}:${capability}`} productId={productId} projectId={projectId}
                    tenantId={tenantId ?? configuration?.value.scope.tenant_id ?? ''} capability={capability} options={options}
                    current={{ connection: selectedConnection, region, source: input, branch: branch ?? undefined,
                      continuum: capability === 'vulnerability_remediation' ? continuum : undefined }}
                    onPopulate={patch => {
                      if (editingLocked) return false;
                      if (patch.connection) setConnection(String(options.connections.findIndex(ref => referenceKey(ref) === referenceKey(patch.connection))));
                      if (patch.region) setRegion(patch.region);
                      if (patch.source) {
                        const index = options.sources.findIndex(ref => referenceKey(ref) === referenceKey(patch.source));
                        if (index >= 0) chooseInputs(capability, [String(index)]);
                      }
                      if (patch.branch) {
                        if (capability === 'code_review') setCodeReviewBranch(patch.branch); else setContinuumBranch(patch.branch);
                        setBranchEdits(current => new Set([...current, capability]));
                      }
                      if (patch.continuum) setContinuum(patch.continuum);
                      if (patch.connection || patch.region) setOverrideReason(current => current || 'Filled from the selected Product target by ADP Agent.');
                      editCapability(capability);
                      return true;
                    }} />
                </div>}
              </section>;
            })}
          </div>
        </fieldset>
        <footer className="security-setup-footer"><div className="security-actions">
          <button className="product-primary" type="submit" disabled={saveDisabled || operations.busy}>{busy ? 'Saving…' : 'Save setup'}</button>
          {configuration && <a href="#l5-security-results">View results →</a>}
        </div><button type="button" className="product-text-button" disabled={busy} onClick={() => setPanel('advanced')}>Advanced settings</button></footer>
        <DevOpsSetupPanel title="Advanced Security settings" open={panel === 'advanced'} onClose={() => setPanel(null)} busy={busy}>
          <p>Shared Product context, access and execution limits.</p>
          <fieldset disabled={editingLocked}>
          <section className="security-setup-step" aria-labelledby="security-inputs-title">
            <header><div><h3 id="security-inputs-title">Which Product inputs should it use?</h3><p>Saved inputs are selected. Add missing repositories or documents in the Product profile.</p></div></header>
            <div className="security-product-context">
              <div><span>Product purpose</span><strong>{previous?.purpose || (configuration ? 'Add a purpose in the Product profile' : 'Read from the Product profile when you save')}</strong><small>{previous?.purpose ? origin('purpose') : configuration ? 'Needs Product input' : 'Not saved yet'}</small></div>
              <div><span>Data classification</span><strong>{previous?.classification || (configuration ? 'Set in the Product profile' : 'Read from the Product profile when you save')}</strong><small>{previous?.classification ? origin('classification') : configuration ? 'Needs Product input' : 'Not saved yet'}</small></div>
            </div>
            <div className="security-source-groups" role="group" aria-label="Source revisions for Security">{(['document', 'repository_commit'] as const).map(type => {
              const choices = options.sources.map((source, index) => ({ source, index })).filter(item => item.source.record_type === type);
              return <fieldset key={type}><legend>{type === 'document' ? 'Architecture documents' : 'Repositories'}</legend>
                <p>{type === 'document' ? 'For threat modeling. Choose a document that explains the system, its data and its architecture.' : 'For code scanning. ADP scans the complete saved revision; you can limit a run to a pull request later.'}</p>
                {choices.map(({ source, index }) => <label key={referenceKey(source)} className="security-source-choice">
                  <input type="checkbox" checked={sources.includes(String(index))} onChange={event => { setSourceSelectionTouched(true); setEditedCapabilities(new Set(assessmentCapabilities)); setManualEdits(new Set(assessmentCapabilities)); setScheduleEdits(new Set(assessmentCapabilities)); setSources(current => event.target.checked ? [...current, String(index)] : current.filter(item => item !== String(index))); }} />
                  <span><strong>{sourceName(source)}</strong><small>{previous?.source_refs.some(saved => referenceKey(saved) === referenceKey(source)) ? origin('source_refs') : 'Available from Product'} · Revision {source.record_revision.slice(0, 12)}</small></span>
                </label>)}
                {!choices.length && <p className="security-missing-input">{type === 'document' ? 'No architecture document is available. Add and verify one in the Product profile.' : 'No repository is available. Connect and verify a repository in the Product profile.'}</p>}
              </fieldset>;
            })}</div>
            <div className="security-setup-links"><a href={profileUrl}>Open Product profile</a>
              {configuration && <button type="button" className="product-text-button" onClick={() => setPanel('profile')}>Review profile updates</button>}</div>
          </section>
              <label>Who can see results?<select value={visibility} onChange={event => setVisibility(event.target.value as typeof visibility)}><option value="only_me">Only me</option><option value="product_team">Product team</option></select></label>
          {needsReason && <label className="security-change-reason">Why use these Security settings?<input aria-label="Why use these Security settings?" name="override-reason" value={overrideReason} onChange={event => setOverrideReason(event.target.value)} placeholder="For example, assess the production account using the reviewed design" /><small>Explain your connection, region or source change. Other services keep their existing settings.</small></label>}
          </fieldset>
        <ServiceDisclosure title="Monitoring preferences" hint="Advanced polling and stall detection">
        <fieldset className="space-y-2"><legend>Assessment monitoring policy</legend>
          <label className="block">Poll interval (seconds) <input form={formId} type="number" min={60} max={900} value={pollInterval} onChange={event => setPollInterval(Number(event.target.value))} /></label>
          <label className="block">Poll grace (seconds) <input form={formId} type="number" min={60} max={900} value={pollGrace} onChange={event => setPollGrace(Number(event.target.value))} /></label>
          <label className="block">Suspected stall after (seconds, optional) <input form={formId} type="number" min={Math.max(600, 2 * pollInterval)} max={86400} value={stallAfter} onChange={event => setStallAfter(event.target.value)} /></label>
          <p>A suspected stall is advisory and never starts another assessment.</p>
        </fieldset>
        </ServiceDisclosure>
          <button type="button" disabled={!configuration || editingLocked || editedSinceRefresh} onClick={() => setPanel('access')}>Advanced access controls</button>
          <fieldset disabled={editingLocked}><SecurityLimits value={limits} onChange={value => { setLimits(value); setLimitsTouched(true); }} /></fieldset>
          {operations && <button type="button" disabled={editingLocked || editedSinceRefresh} onClick={() => { setPanel(null); operations.openOptions(); }}>Advanced run options</button>}
          <button type="button" onClick={() => setPanel(null)}>Done</button><p>Use Save setup to apply your changes.</p>
          <div className="security-setup-diagnostics" onKeyDown={event => { if (event.key === 'Enter' && event.target instanceof HTMLInputElement) event.preventDefault(); }}><details><summary>Saved references and diagnostics</summary>
            <p>Configuration: {configuration?.value.state ?? 'Not saved'}. Missing requirements: {configuration?.value.gaps.join(', ') || 'None reported'}.</p>
            <p>AWS connection: {previous?.connection_ref?.record_id ?? 'Not saved'}</p>
            <ul>{previous?.source_refs.map(source => <li key={referenceKey(source)}>{source.record_type}: {source.record_id} · revision {source.record_revision}</li>)}</ul>
          </details>
          {configuration && <SourceCapturePreflight productId={productId} projectId={projectId} configurationId={configuration.value.configuration_id} configurationRevision={configuration.value.revision} disabled={editingLocked || editedSinceRefresh} />}
          <fieldset disabled={busy}><SecurityEvidencePanel productId={productId} projectId={projectId} tenantId={tenantId} onReconciled={handleEvidenceReconciled} onChallenge={handleEvidenceChallenge} /></fieldset></div>
        </DevOpsSetupPanel>
      </form>}
      <DevOpsSetupPanel title="Security workspace" open={panel === 'workspace'} onClose={() => setPanel(null)}>
        {bindingsPanel ?? <p>Save setup before connecting a Security workspace.</p>}
      </DevOpsSetupPanel>
      <DevOpsSetupPanel title="Security access" open={panel === 'access'} onClose={() => setPanel(null)}>
        <L5OwnerConsent service="security" guided productId={productId} projectId={projectId} configuration={configuration?.value ?? null} disabled={editingLocked || editedSinceRefresh} />
      </DevOpsSetupPanel>
      <DevOpsSetupPanel title="Product profile updates" open={panel === 'profile'} onClose={() => setPanel(null)} busy={busy}>
        {configuration && <SecurityProfileRefresh key={`${productId}:${projectId}:${configuration.value.hash}`} productId={productId} projectId={projectId}
          configuration={configuration} disabled={editingLocked} dirty={editedSinceRefresh} onBusy={value => { setBusy(value); if (value) onRead?.(null, null); }} onApplied={load}
          onUncertain={() => { setConflicted(true); onRead?.(null, null); }} onAccessDenied={() => { setOptions(null); setConfiguration(null); onRead?.(null, null); onAccessDenied?.(); }} />}
      </DevOpsSetupPanel>
    </ServiceSection>
    {operations?.dialogs}
    <ServiceSection service="security" step="results" description="Select a run to follow live progress, review findings and track remediation.">
      {operations?.history ?? assessmentsPanel}
      {typeof resultsPanel === 'function' ? resultsPanel(operations) : resultsPanel ?? <p>Results appear here after an assessment produces output.</p>}
    </ServiceSection>
  </section>}</SecurityRuns></ProductSourceNameContext.Provider>;
}
