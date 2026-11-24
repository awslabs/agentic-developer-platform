import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { apiClient } from '@/services/api';
import { getModelCatalogue, getPreferences } from '@/services/personaModelsSelf';
import ProductGitlabAutomation from '@/pages/products/ProductGitlabAutomation';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), put: vi.fn() } }));
vi.mock('@/services/personaModelsSelf', () => ({ getModelCatalogue: vi.fn(), getPreferences: vi.fn() }));
vi.mock('@/services/auth', () => ({ getAccessToken: vi.fn() }));

const config = {
  available: true, enabled: true, revision: 0, status: 'preparing',
  personas: ['agent-codex-developer', 'agent-codex-reviewer'], repositories: [],
};
beforeEach(() => vi.mocked(getPreferences).mockResolvedValue({ principal_kind: 'human', principal_id: 'current-user', entries: [] }));
afterEach(() => vi.clearAllMocks());

describe('Product GitLab automation', () => {
  it('shows automatic setup without an enable action or a configuration write', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(config);
    render(<ProductGitlabAutomation productId="product-a" />);
    expect(await screen.findByRole('status')).toHaveTextContent('Preparing repositories and agent access automatically');
    expect(screen.queryByRole('button', { name: 'Enable GitLab' })).not.toBeInTheDocument();
    expect(apiClient.put).not.toHaveBeenCalled();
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

  it('enables AI-DLC with its canonical persona identity', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(config);
    vi.mocked(apiClient.put).mockResolvedValue({});
    render(<ProductGitlabAutomation productId="product-a" />);
    fireEvent.click(await screen.findByRole('checkbox', { name: 'AI-DLC' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save allowed agents' }));
    await waitFor(() => expect(apiClient.put).toHaveBeenCalledWith('/v1/products/product-a/gitlab/automation', {
      enabled: true, personas: [...config.personas, 'aidlc'], expected_revision: 0,
    }));
  });

  it('pauses without applying unsaved persona changes', async () => {
    vi.mocked(apiClient.get).mockResolvedValueOnce(config).mockResolvedValue({ ...config, enabled: false, revision: 1, status: 'disabled' });
    vi.mocked(apiClient.put).mockResolvedValue({});
    render(<ProductGitlabAutomation productId="product-a" />);
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Developer' }));
    fireEvent.click(screen.getByRole('button', { name: 'Pause GitLab agents' }));
    await waitFor(() => expect(apiClient.put).toHaveBeenCalledWith('/v1/products/product-a/gitlab/automation', {
      enabled: false, personas: config.personas, expected_revision: 0,
    }));
    expect(await screen.findByRole('button', { name: 'Resume GitLab agents' })).toBeEnabled();
    expect(screen.getByRole('status')).toHaveTextContent('paused');
  });

  it('preserves a pause when saving personas and allows explicit resume', async () => {
    const paused = { ...config, enabled: false, revision: 2, status: 'disabled' };
    vi.mocked(apiClient.get).mockResolvedValueOnce(paused).mockResolvedValue({ ...paused, revision: 3, personas: ['agent-codex-reviewer'] });
    vi.mocked(apiClient.put).mockResolvedValue({});
    render(<ProductGitlabAutomation productId="product-b" />);
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Developer' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save allowed agents' }));
    await waitFor(() => expect(apiClient.put).toHaveBeenLastCalledWith('/v1/products/product-b/gitlab/automation', {
      enabled: false, personas: ['agent-codex-reviewer'], expected_revision: 2,
    }));
    await waitFor(() => expect(apiClient.get).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole('button', { name: 'Resume GitLab agents' }));
    await waitFor(() => expect(apiClient.put).toHaveBeenLastCalledWith('/v1/products/product-b/gitlab/automation', {
      enabled: true, personas: ['agent-codex-reviewer'], expected_revision: 3,
    }));
  });

  it('reports a failed pause without claiming agents are paused', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(config);
    vi.mocked(apiClient.put).mockRejectedValue(new Error('stale revision'));
    render(<ProductGitlabAutomation productId="product-a" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Pause GitLab agents' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('could not be saved');
    expect(screen.getByRole('status')).toHaveTextContent('Preparing repositories');
    expect(screen.queryByRole('button', { name: 'Resume GitLab agents' })).not.toBeInTheDocument();
  });
});


it('separates connected repositories from missing personal model setup', async () => {
  vi.mocked(apiClient.get).mockResolvedValue({ ...config, status: 'ready', repositories: [{ project_id: 3, repository: 'product/api' }] });
  render(<ProductGitlabAutomation productId="product-a" />);
  expect(await screen.findByRole('status')).toHaveTextContent('GitLab repositories ready');
  await waitFor(() => expect(screen.getByLabelText('Your GitLab agent models')).toHaveTextContent('Choose a model'));
  expect(screen.getByRole('link', { name: 'Open Agent Models' })).toHaveAttribute('href', '/settings/agent-models');
  expect(getModelCatalogue).not.toHaveBeenCalled();
});

it('uses destination evidence rather than basic model selectability', async () => {
  vi.mocked(apiClient.get).mockResolvedValue({ ...config, personas: ['agent-codex-developer'] });
  vi.mocked(getPreferences).mockResolvedValue({ entries: [{ persona_key: 'agent-codex-developer', effective_model_id: 'model',
    effective_is_candidate: false, harness_contract_revision: '0.155.1' }] } as Awaited<ReturnType<typeof getPreferences>>);
  vi.mocked(getModelCatalogue).mockResolvedValue({ models: [{ canonical_model_id: 'model', selectable: true, invocable: null,
    evidence: null, harness_contract_revision: '0.155.1' }] } as Awaited<ReturnType<typeof getModelCatalogue>>);
  render(<ProductGitlabAutomation productId="product-a" />);
  await waitFor(() => expect(screen.getByLabelText('Your GitLab agent models')).toHaveTextContent('need an availability check'));
  expect(getModelCatalogue).toHaveBeenCalledWith('agent-codex-developer', expect.any(AbortSignal), true);
});
