import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import ProductGitlabCi from '@/pages/products/ProductGitlabCi';

describe('Product GitLab CI', () => {
  it('uses named existing environments and preserves other selections', () => {
    const onSave = vi.fn();
    render(<ProductGitlabCi disabled={false} onSave={onSave} configuration={{ environments: [
      { id: 'dev', name: 'Development', authorized: true, can_authorize: true },
      { id: 'prod', name: 'Production', authorized: false, can_authorize: true },
      { id: 'other', name: 'Shared', authorized: false, can_authorize: false },
    ] }} />);
    expect(onSave).not.toHaveBeenCalled();
    expect(screen.getByRole('checkbox', { name: /Shared/ })).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Production' }));
    expect(onSave).toHaveBeenLastCalledWith(['dev', 'prod']);
    fireEvent.click(screen.getByRole('checkbox', { name: 'Development' }));
    expect(onSave).toHaveBeenLastCalledWith([]);
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
  });

  it('supports build and test without an AWS environment', () => {
    render(<ProductGitlabCi disabled={false} onSave={vi.fn()} configuration={{ environments: [] }} />);
    expect(screen.getByText(/Build and test jobs do not need AWS access/)).toBeInTheDocument();
  });
});
