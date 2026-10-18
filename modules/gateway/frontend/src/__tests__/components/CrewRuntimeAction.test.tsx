import { beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import CrewRuntimeAction from '@/components/chat/CrewRuntimeAction';
import SettingsRuntime from '@/pages/SettingsRuntime';

import { RUNTIME_OPTIONS } from '@/hooks/useCrewRuntime';

type Runtime = { choice: string; allowed: boolean; hostAllowed: boolean; loading: boolean; setChoice: ReturnType<typeof vi.fn> };
const withOptions = (runtime: Runtime) => ({ ...runtime,
  options: RUNTIME_OPTIONS.filter(option => !option.requires || (option.requires === 'eks-pod' ? runtime.allowed : runtime.hostAllowed)) });
let runtime: Runtime = { choice: 'adp-assistant', allowed: false, hostAllowed: false, loading: false, setChoice: vi.fn() };
vi.mock('@/hooks/useCrewRuntime', async () => {
  const actual = await vi.importActual<typeof import('@/hooks/useCrewRuntime')>('@/hooks/useCrewRuntime');
  return { ...actual, useCrewRuntime: () => withOptions(runtime) };
});
vi.mock('@/components/chat/OpenMyCrew', () => ({ default: () => <button>Open my Crew</button> }));
vi.mock('@/components/chat/OpenMyCrewBox', () => ({ default: () => <button>Open my EC2 Crew</button> }));

beforeEach(() => {
  runtime = { choice: 'adp-assistant', allowed: false, hostAllowed: false, loading: false, setChoice: vi.fn() };
});

it('does not show the Crew action without a policy-permitted runtime selection', () => {
  const view = render(<CrewRuntimeAction handoffUrl="https://crew.example.test/crew/handoff" />);
  expect(screen.queryByRole('button', { name: 'Open my Crew' })).not.toBeInTheDocument();
  runtime = { ...runtime, choice: 'kirocrew-eks', allowed: true };
  view.rerender(<CrewRuntimeAction handoffUrl="https://crew.example.test/crew/handoff" />);
  expect(screen.getByRole('button', { name: 'Open my Crew' })).toBeInTheDocument();
  runtime = { ...runtime, allowed: false };
  view.rerender(<CrewRuntimeAction handoffUrl="https://crew.example.test/crew/handoff" />);
  expect(screen.queryByRole('button', { name: 'Open my Crew' })).not.toBeInTheDocument();
});

it('offers only ADP assistant when the tenant forbids EKS and keeps pending policy hidden', () => {
  runtime = { ...runtime, loading: true };
  const view = render(<SettingsRuntime />);
  expect(screen.getByRole('combobox', { name: 'Runtime' })).toBeDisabled();
  expect(screen.queryByRole('option', { name: 'Kiro Crew on EKS' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Enroll my Crew box' })).not.toBeInTheDocument();
  runtime = { ...runtime, loading: false, allowed: false };
  view.rerender(<SettingsRuntime />);
  // Claude Code in a sandbox needs no Crew grant: it runs in the admitted ADP sandbox (#8115).
  expect(screen.getAllByRole('option').map(option => option.textContent)).toEqual([
    'ADP assistant (quick answers)', 'Claude Code in a sandbox (persistent, tools and workspace)']);
  expect(screen.queryByRole('button', { name: 'Enroll my Crew box' })).not.toBeInTheDocument();
});

it('lets anyone choose Claude Code in a sandbox as the default runtime', () => {
  render(<SettingsRuntime />);
  fireEvent.change(screen.getByRole('combobox', { name: 'Runtime' }), { target: { value: 'claude-code' } });
  expect(runtime.setChoice).toHaveBeenCalledWith('claude-code');
});

it('allows a permitted tenant to choose Kiro Crew on EKS', () => {
  runtime = { ...runtime, allowed: true };
  render(<SettingsRuntime />);
  fireEvent.change(screen.getByRole('combobox', { name: 'Runtime' }), { target: { value: 'kirocrew-eks' } });
  expect(runtime.setChoice).toHaveBeenCalledWith('kirocrew-eks');
});

it('shows box enrollment only after an EC2 policy grant, not an EKS-only grant', () => {
  runtime = { ...runtime, allowed: true };
  const view = render(<SettingsRuntime />);
  expect(screen.queryByRole('button', { name: 'Enroll my Crew box' })).not.toBeInTheDocument();
  runtime = { ...runtime, allowed: false, hostAllowed: true };
  view.rerender(<SettingsRuntime />);
  expect(screen.getByRole('button', { name: 'Enroll my Crew box' })).toBeInTheDocument();
});

it('shows the EC2 choice and action only for a permitted host runtime', () => {
  runtime = { ...runtime, hostAllowed: true };
  const view = render(<SettingsRuntime />);
  fireEvent.change(screen.getByRole('combobox', { name: 'Runtime' }), { target: { value: 'kirocrew-ec2' } });
  expect(runtime.setChoice).toHaveBeenCalledWith('kirocrew-ec2');
  view.unmount();
  runtime = { ...runtime, choice: 'kirocrew-ec2' };
  const action = render(<CrewRuntimeAction handoffUrl="https://crew.example.test/crew/handoff" />);
  expect(screen.getByRole('button', { name: 'Open my EC2 Crew' })).toBeInTheDocument();
  runtime = { ...runtime, hostAllowed: false };
  action.rerender(<CrewRuntimeAction handoffUrl="https://crew.example.test/crew/handoff" />);
  expect(screen.queryByRole('button', { name: 'Open my EC2 Crew' })).not.toBeInTheDocument();
});
