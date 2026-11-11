import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { apiClient } from '@/services/api';
import ProductGitlabAutomation from '@/pages/products/ProductGitlabAutomation';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), put: vi.fn() } }));
vi.mock('@/services/auth', () => ({ getAccessToken: vi.fn() }));

const config = {
  available: true, enabled: false, revision: 0, status: 'not_enabled',
  personas: ['agent-codex-developer', 'agent-codex-reviewer'], repositories: [],
};
afterEach(() => vi.clearAllMocks());

describe('Product GitLab automation', () => {
  it('enables the selected Product and shows asynchronous progress', async () => {
    vi.mocked(apiClient.get).mockResolvedValueOnce(config).mockResolvedValue({ ...config, enabled: true, revision: 1, status: 'preparing' });
    vi.mocked(apiClient.put).mockResolvedValue({});
    render(<ProductGitlabAutomation productId="product-a" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Enable GitLab' }));
    await waitFor(() => expect(apiClient.put).toHaveBeenCalledWith('/v1/products/product-a/gitlab/automation', {
      enabled: true, personas: config.personas, expected_revision: 0,
    }));
    expect(await screen.findByRole('status')).toHaveTextContent('Preparing repositories');
    expect(screen.queryByLabelText('Operations')).not.toBeInTheDocument();
  });

  it('saves only selected personas against the observed revision', async () => {
    vi.mocked(apiClient.get).mockResolvedValue({ ...config, enabled: true, revision: 4, status: 'ready', repositories: [{ project_id: 3, repository: 'product/api' }] });
    vi.mocked(apiClient.put).mockResolvedValue({});
    render(<ProductGitlabAutomation productId="product-b" />);
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Developer' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save allowed agents' }));
    await waitFor(() => expect(apiClient.put).toHaveBeenCalledWith('/v1/products/product-b/gitlab/automation', {
      enabled: true, personas: ['agent-codex-reviewer'], expected_revision: 4,
    }));
    expect(screen.getByRole('status')).toHaveTextContent('1 repository connected');
    expect(screen.getByRole('list')).toHaveTextContent('api');
  });

  it('reports failed saves without claiming enablement', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(config);
    vi.mocked(apiClient.put).mockRejectedValue(new Error('stale revision'));
    render(<ProductGitlabAutomation productId="product-a" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Enable GitLab' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('could not be saved');
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });
});
