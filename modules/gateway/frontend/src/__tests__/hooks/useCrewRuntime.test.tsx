import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { useCrewRuntime } from '@/hooks/useCrewRuntime';
import { apiClient } from '@/services/api';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn() } }));

beforeEach(() => {
  window.localStorage.clear();
  vi.mocked(apiClient.get).mockReset();
});

afterEach(() => window.localStorage.clear());

it('reveals the Crew selection only after a successful policy read', async () => {
  let finish!: (value: { allowed_targets: string[] }) => void;
  vi.mocked(apiClient.get).mockReturnValue(new Promise(resolve => { finish = resolve; }));
  const { result } = renderHook(useCrewRuntime);
  expect(result.current.loading).toBe(true);
  expect(result.current.allowed).toBe(false);
  finish({ allowed_targets: ['eks-pod'] });
  await waitFor(() => expect(result.current.allowed).toBe(true));
  expect(result.current.hostAllowed).toBe(false);
  act(() => result.current.setChoice('kirocrew-eks'));
  await waitFor(() => expect(result.current.choice).toBe('kirocrew-eks'));
  expect(apiClient.get).toHaveBeenCalledWith('/crew/runtime');
});

it('hides a saved Crew choice when policy denies it or the request fails', async () => {
  window.localStorage.setItem('adp_crew_runtime', JSON.stringify('kirocrew-eks'));
  vi.mocked(apiClient.get).mockResolvedValueOnce({ allowed_targets: ['ec2-instance'] });
  const first = renderHook(useCrewRuntime);
  await waitFor(() => expect(first.result.current.loading).toBe(false));
  expect(first.result.current.choice).toBe('adp-assistant');
  expect(first.result.current.hostAllowed).toBe(true);
  first.unmount();
  vi.mocked(apiClient.get).mockRejectedValueOnce(new Error('backend unavailable'));
  const second = renderHook(useCrewRuntime);
  await waitFor(() => expect(second.result.current.loading).toBe(false));
  expect(second.result.current.allowed).toBe(false);
  expect(second.result.current.hostAllowed).toBe(false);
  expect(second.result.current.choice).toBe('adp-assistant');
});

it('retains the EC2 choice only while EC2 is permitted', async () => {
  window.localStorage.setItem('adp_crew_runtime', JSON.stringify('kirocrew-ec2'));
  vi.mocked(apiClient.get).mockResolvedValueOnce({ allowed_targets: ['ec2-instance'] });
  const first = renderHook(useCrewRuntime);
  await waitFor(() => expect(first.result.current.choice).toBe('kirocrew-ec2'));
  first.unmount();
  vi.mocked(apiClient.get).mockResolvedValueOnce({ allowed_targets: ['eks-pod'] });
  const second = renderHook(useCrewRuntime);
  await waitFor(() => expect(second.result.current.loading).toBe(false));
  expect(second.result.current.choice).toBe('adp-assistant');
});
