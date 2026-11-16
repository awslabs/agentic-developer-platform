import { describe, expect, it } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import SecurityRunStages from '@/pages/products/services/SecurityRunStages';
import type { SecurityRun } from '@/services/l5Services';

describe('Security assessment stages', () => {
  it.each([
    ['admitted', ['In progress', 'Pending', 'Pending', 'Pending']],
    ['running', ['Complete', 'In progress', 'Pending', 'Pending']],
    ['collecting', ['Complete', 'Complete', 'In progress', 'Pending']],
    ['succeeded', ['Complete', 'Complete', 'Complete', 'Complete']],
  ])('shows the confirmed stages for %s', (state, expected) => {
    render(<SecurityRunStages run={{ state } as SecurityRun} />);
    const rows = within(screen.getByRole('list', { name: 'Assessment progress' })).getAllByRole('listitem');
    rows.forEach((row, index) => expect(row).toHaveTextContent(expected[index]));
    expect(rows.filter(row => row.getAttribute('aria-current') === 'step')).toHaveLength(1);
  });

  it.each(['outcome_unknown', 'blocked', 'failed', 'partial', 'cancel_requested', 'expired'])('does not infer completed phases for %s', state => {
    render(<SecurityRunStages run={{ state } as SecurityRun} />);
    expect(screen.getByRole('status')).toHaveTextContent(state.replace(/_/g, ' '));
    expect(screen.queryByRole('list')).not.toBeInTheDocument();
  });

  it.each([['materialize', 0], ['submit', 1], ['poll', 1], ['collect', 2]] as const)('shows the retained %s failure at its known assessment stage', (stage, index) => {
    render(<SecurityRunStages run={{ state: 'failed', monitoring: { last_poll_error: { code: 'operation_failed', stage } } } as SecurityRun} />);
    const rows = within(screen.getByRole('list', { name: 'Assessment progress' })).getAllByRole('listitem');
    expect(rows[index]).toHaveTextContent('Failed');
    expect(rows[index]).toHaveAttribute('aria-current', 'step');
    expect(rows.at(-1)).toHaveTextContent('Not reached');
  });
});
