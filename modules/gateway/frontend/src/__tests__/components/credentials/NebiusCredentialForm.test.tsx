import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { NebiusCredentialForm } from '@/components/credentials/NebiusCredentialForm';
import { apiClient } from '@/services/api';

vi.mock('@/services/api', () => ({ apiClient: { put: vi.fn() } }));

function renderForm() {
  const onSaved = vi.fn();
  render(<NebiusCredentialForm onSaved={onSaved} onCancel={vi.fn()} />);
  return onSaved;
}
async function metadata() {
  await userEvent.type(screen.getByLabelText('Credential label'), 'gpu-cloud');
  await userEvent.type(screen.getByLabelText('Nebius tenant ID'), 'tenant-example');
}
async function upload(value: string) {
  const file = new File([value], 'credentials.json', { type: 'application/json' });
  Object.defineProperty(file, 'text', { value: async () => value });
  await userEvent.upload(screen.getByLabelText('Nebius credentials.json'), file);
}
const fixture = JSON.stringify({ 'subject-credentials': {
  type: 'JWT', alg: 'RS256', kid: 'public-key-example', iss: 'service-account-example', sub: 'service-account-example',
  'private-key': '-----BEGIN PRIVATE KEY-----\nfixture-only\n-----END PRIVATE KEY-----',
} }, null, 2) + '\n';

describe('Nebius personal vault registration', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(apiClient.put).mockImplementation(async (path, body) => ({
      id: path.split('/').at(-1), service: 'nebius', scope: 'user', agent_consent: false,
      label: 'gpu-cloud', credential_type: (body as { credential_type: string }).credential_type,
    }));
  });

  it('stores the original service-account JSON and tenant through the existing idempotent vault route', async () => {
    const saved = renderForm();
    await metadata();
    await upload(fixture);
    fireEvent.submit(screen.getByRole('form', { name: 'Add Nebius compute credentials' }));
    await waitFor(() => expect(saved).toHaveBeenCalledOnce());
    const [path, body] = vi.mocked(apiClient.put).mock.calls[0];
    expect(path).toMatch(/^\/auth\/credentials\/[0-9a-f-]{36}$/);
    expect(body).toEqual({ service: 'nebius', label: 'gpu-cloud', credential_type: 'config_file', value: fixture,
      scope_hint: 'user', scopes: { nebius_tenant_id: 'tenant-example' } });
    expect(apiClient.put).toHaveBeenCalledOnce();
    expect(saved.mock.calls[0][0].agent_consent).toBe(false);
    expect(document.body.textContent).not.toContain('fixture-only');
  });

  it('stores a raw IAM access token as bearer, never as a generic API key', async () => {
    const saved = renderForm();
    await metadata();
    await userEvent.selectOptions(screen.getByLabelText('Credential type'), 'bearer');
    const token = screen.getByLabelText('IAM access token');
    expect(token).toHaveAttribute('type', 'password');
    await userEvent.type(token, 'fixture-iam-token');
    fireEvent.submit(screen.getByRole('form', { name: 'Add Nebius compute credentials' }));
    await waitFor(() => expect(saved).toHaveBeenCalledOnce());
    expect(vi.mocked(apiClient.put).mock.calls[0][1]).toMatchObject({ credential_type: 'bearer', value: 'fixture-iam-token' });
    expect(token).toHaveValue('');
  });

  it.each(['not-json-secret', JSON.stringify({ 'subject-credentials': { type: 'JWT', alg: 'HS256', 'private-key': 'secret' } })])(
    'refuses malformed credential files without leaking contents or making a request', async value => {
      renderForm();
      await metadata();
      await upload(value);
      fireEvent.submit(screen.getByRole('form', { name: 'Add Nebius compute credentials' }));
      expect(await screen.findByRole('alert')).toHaveTextContent('Check the label and tenant ID');
      expect(document.body.textContent).not.toContain(value);
      expect(apiClient.put).not.toHaveBeenCalled();
    });

  it('retries the identical UUID and body after a lost response and never renders upstream secret errors', async () => {
    vi.mocked(apiClient.put).mockRejectedValueOnce(new Error('sensitive-upstream-fixture'));
    const saved = renderForm();
    await metadata();
    await upload(fixture);
    fireEvent.submit(screen.getByRole('form', { name: 'Add Nebius compute credentials' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Registration was not confirmed');
    expect(document.body.textContent).not.toContain('sensitive-upstream-fixture');
    expect(screen.getByLabelText('Credential label')).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: 'Retry same registration' }));
    await waitFor(() => expect(saved).toHaveBeenCalledOnce());
    expect(vi.mocked(apiClient.put).mock.calls[1]).toEqual(vi.mocked(apiClient.put).mock.calls[0]);
  });
});
