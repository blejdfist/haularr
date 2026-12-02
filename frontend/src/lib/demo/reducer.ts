import type { DemoState } from './state';

export type Action = { type: string; [k: string]: unknown };

/** A refusal the fake backend answers like the real one would. */
export class DemoError extends Error {
  constructor(
    public status: number,
    public detail: string,
  ) {
    super(detail);
  }
}

/** Apply an action to a copy of the state; the input is never mutated. */
export function reduce(state: DemoState, action: Action): DemoState {
  const next = structuredClone(state);
  switch (action.type) {
    default:
      throw new DemoError(404, 'Not available in the demo');
  }
  return next;
}
