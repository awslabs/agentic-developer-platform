import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import WellArchitectedBindingSetup from '@/pages/products/services/WellArchitectedBindingSetup';
import { getWellArchitectedBindingOperation, type SecurityBindingOperation, type Versioned, type WellArchitectedConfiguration } from '@/services/l5Services';
import { selectWellArchitectedProfile, setupWellArchitectedBinding } from '@/services/wellArchitectedBindings';

vi.mock('@/services/wellArchitectedBindings', () => ({ selectWellArchitectedProfile: vi.fn(), setupWellArchitectedBinding: vi.fn() }));
vi.mock('@/services/l5Services', async original => ({ ...await original<typeof import('@/services/l5Services')>(), getWellArchitectedBindingOperation: vi.fn() }));
const scope = { tenant_id: 'tenant', product_id: 'product', project_id: 'project', relationship_revision: '1', owner_id: 'owner' };
const connection = { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'connection', record_type: 'connection', record_id: 'connection', record_revision: 'version' };
const configuration = { value: { scope, configuration_id: 'configuration', revision: 3, hash: 'hash', settings: { connection_ref: connection } }, etag: '"3"' } as Versioned<WellArchitectedConfiguration>;
const profileArn = 'arn:aws:wellarchitected:us-east-1:000000000000:agent-profile/example';
const selection = { configuration_revision: 3, provider_contacted: true as const, state: 'ready', gaps: [],
  native_resource_ref: { ...connection, record_type: 'agent_profile', record_id: profileArn, record_revision: 'a'.repeat(64) } };
const operation: SecurityBindingOperation = { operation_id: 'operation', action: 'create', binding_id: 'binding', revision: 1, state: 'accepted', gaps: [] };
const props = { productId: 'product', projectId: 'project', configuration, disabled: false, allowSetup: true,
  onInvalidate: vi.fn(), onBusyChange: vi.fn(), onRefresh: vi.fn<() => Promise<void>>(), onAccessDenied: vi.fn() };
const restore = () => userEvent.click(screen.getByRole('button', { name: 'Read retained setup receipt' }));
const submit = () => userEvent.click(screen.getByRole('button', { name: 'Set up review binding' }));

beforeEach(() => {
  vi.resetAllMocks(); sessionStorage.clear();
  vi.mocked(setupWellArchitectedBinding).mockResolvedValue({ value: operation, etag: '"1"' });
  vi.mocked(selectWellArchitectedProfile).mockResolvedValue(selection);
  vi.mocked(getWellArchitectedBindingOperation).mockResolvedValue({ ...operation, state: 'succeeded' });
  props.onRefresh.mockResolvedValue();
});

describe('Well-Architected binding setup', () => {
  it('retains the original create and reads its status after a binding appears', async () => {
    const view = render(<WellArchitectedBindingSetup {...props} />);
    expect(screen.getByRole('button', { name: 'Set up review binding' })).toBeDisabled();
    await restore(); await submit(); await screen.findByText(/Setup operation operation: accepted/);
    expect(setupWellArchitectedBinding).toHaveBeenCalledWith('product', 'project', { action: 'create', configuration_revision: 3 }, expect.stringMatching(/^[A-Za-z0-9_-]{16,128}$/));
    view.rerender(<WellArchitectedBindingSetup {...props} allowSetup={false} />);
    await userEvent.click(screen.getByRole('button', { name: 'Read setup receipt' }));
    await screen.findByText(/Setup operation operation: succeeded/);
    expect(screen.getByRole('button', { name: 'Set up review binding' })).toBeDisabled();
    expect(setupWellArchitectedBinding).toHaveBeenCalledOnce();
  });

  it('replays a lost response after remount with the original identity and body', async () => {
    vi.mocked(setupWellArchitectedBinding).mockRejectedValueOnce(new Error('lost response'));
    const view = render(<WellArchitectedBindingSetup {...props} />); await restore(); await submit(); await screen.findByRole('alert');
    const original = vi.mocked(setupWellArchitectedBinding).mock.calls[0];
    view.unmount(); render(<WellArchitectedBindingSetup {...props} />); await restore();
    expect(screen.getByRole('button', { name: 'Set up review binding' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Replay original setup' })).toBeDisabled();
    await userEvent.click(screen.getByLabelText('I reviewed the original setup request'));
    await userEvent.click(screen.getByRole('button', { name: 'Replay original setup' }));
    await screen.findByText(/Setup operation operation: accepted/);
    expect(vi.mocked(setupWellArchitectedBinding).mock.calls[1]).toEqual(original);
  });

  it('requires native profile validation and review before linking', async () => {
    vi.mocked(setupWellArchitectedBinding).mockResolvedValue({ value: { ...operation, action: 'link' }, etag: '"1"' });
    render(<WellArchitectedBindingSetup {...props} />); await restore();
    await userEvent.selectOptions(screen.getByLabelText('Review profile setup'), 'link');
    await userEvent.type(screen.getByLabelText('Existing profile ARN'), profileArn);
    expect(screen.getByRole('button', { name: 'Link review binding' })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: 'Validate existing profile' })); await screen.findByText(/Selected profile:/);
    expect(selectWellArchitectedProfile).toHaveBeenCalledWith('product', 'project', 3, profileArn);
    expect(screen.getByRole('button', { name: 'Link review binding' })).toBeDisabled();
    await userEvent.click(screen.getByLabelText('I reviewed this existing profile'));
    await userEvent.click(screen.getByRole('button', { name: 'Link review binding' }));
    await waitFor(() => expect(setupWellArchitectedBinding).toHaveBeenCalledOnce());
    expect(vi.mocked(setupWellArchitectedBinding).mock.calls[0][2]).toEqual({ action: 'link', configuration_revision: 3, native_resource_ref: selection.native_resource_ref });
  });

  it('rejects a foreign profile readback before linking or rendering its identity', async () => {
    vi.mocked(selectWellArchitectedProfile).mockResolvedValue({ ...selection, native_resource_ref: { ...selection.native_resource_ref, project_id: 'foreign' } });
    render(<WellArchitectedBindingSetup {...props} />); await restore();
    await userEvent.selectOptions(screen.getByLabelText('Review profile setup'), 'link');
    await userEvent.type(screen.getByLabelText('Existing profile ARN'), profileArn);
    await userEvent.click(screen.getByRole('button', { name: 'Validate existing profile' })); await screen.findByRole('alert');
    expect(screen.queryByText(/Selected profile:/)).not.toBeInTheDocument();
    expect(setupWellArchitectedBinding).not.toHaveBeenCalled(); expect(props.onAccessDenied).toHaveBeenCalledOnce();
  });

  it('sends no create when local receipt retention fails', async () => {
    render(<WellArchitectedBindingSetup {...props} />); await restore();
    const storage = vi.spyOn(sessionStorage, 'setItem').mockImplementation(() => { throw new Error('unavailable'); });
    try { await submit(); await screen.findByRole('alert'); expect(setupWellArchitectedBinding).not.toHaveBeenCalled(); }
    finally { storage.mockRestore(); }
  });

  it('preserves uncertain receipt but forbids replay under a changed configuration', async () => {
    vi.mocked(setupWellArchitectedBinding).mockRejectedValueOnce(new Error('lost response'));
    const view = render(<WellArchitectedBindingSetup {...props} />); await restore(); await submit(); await screen.findByRole('alert');
    view.rerender(<WellArchitectedBindingSetup {...props} configuration={{ ...configuration, value: { ...configuration.value, revision: 4 } }} />);
    await restore(); await userEvent.click(screen.getByLabelText('I reviewed the original setup request'));
    expect(screen.getByRole('button', { name: 'Replay original setup' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Set up review binding' })).toBeDisabled();
    expect(screen.getByText(/configuration revision 3; receipt: pending/)).toBeInTheDocument();
  });

  it('ignores an old owner response after navigation', async () => {
    let resolve!: (value: Versioned<SecurityBindingOperation>) => void;
    vi.mocked(setupWellArchitectedBinding).mockImplementationOnce(() => new Promise(done => { resolve = done; }));
    const view = render(<WellArchitectedBindingSetup {...props} />); await restore(); await submit();
    view.rerender(<WellArchitectedBindingSetup {...props} configuration={{ ...configuration, value: { ...configuration.value, scope: { ...scope, owner_id: 'other-owner' } } } as Versioned<WellArchitectedConfiguration>} />);
    await act(async () => resolve({ value: operation, etag: '"1"' })); await restore();
    expect(screen.queryByText(/Original setup request/)).not.toBeInTheDocument(); expect(props.onRefresh).not.toHaveBeenCalled();
  });
});
