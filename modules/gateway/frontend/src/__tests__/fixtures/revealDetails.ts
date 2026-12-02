import { fireEvent } from '@testing-library/react';

/** Open disclosures as a reader would before checking retained diagnostics. */
export function revealDetails<T extends HTMLElement | null>(element: T): T {
  const parents: HTMLDetailsElement[] = [];
  for (let parent = element?.parentElement; parent; parent = parent.parentElement) {
    if (parent instanceof HTMLDetailsElement) parents.unshift(parent);
  }
  for (const details of parents) {
    if (!details.open) fireEvent.click(details.querySelector(':scope > summary')!);
  }
  return element;
}
