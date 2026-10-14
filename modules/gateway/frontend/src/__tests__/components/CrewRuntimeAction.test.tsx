import { beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import CrewRuntimeAction from '@/components/chat/CrewRuntimeAction';
import SettingsRuntime from '@/pages/SettingsRuntime';

let runtime = { choice: 'adp-assistant', allowed: false, loading: false, setChoice: vi.fn() };
vi.mock('@/hooks/useCrewRuntime', () => ({ useCrewRuntime: () => runtime }));
vi.mock('@/components/chat/OpenMyCrew', () => ({ default: () => <button>Open my Crew</button> }));

beforeEach(() => {
  runtime = { choice: 'adp-assistant', allowed: false, loading: false, setChoice: vi.fn() };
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
  runtime = { ...runtime, loading: false, allowed: false };
  view.rerender(<SettingsRuntime />);
  expect(screen.getAllByRole('option')).toHaveLength(1);
});

it('allows a permitted tenant to choose Kiro Crew on EKS', () => {
  runtime = { ...runtime, allowed: true };
  render(<SettingsRuntime />);
  fireEvent.change(screen.getByRole('combobox', { name: 'Runtime' }), { target: { value: 'kirocrew-eks' } });
  expect(runtime.setChoice).toHaveBeenCalledWith('kirocrew-eks');
});
