import { reduce, type Action } from './reducer';
import { seed } from './seed';
import type { DemoState } from './state';

type Listener = (prev: DemoState, next: DemoState) => void;

let state: DemoState | null = null;
const listeners = new Set<Listener>();

export const store = {
  get(): DemoState {
    return (state ??= seed(Date.now()));
  },
  dispatch(action: Action): DemoState {
    const prev = this.get();
    state = reduce(prev, action);
    listeners.forEach((fn) => fn(prev, state!));
    return state;
  },
  listen(fn: Listener): () => void {
    listeners.add(fn);
    return () => listeners.delete(fn);
  },
  reset(now: number): void {
    state = seed(now);
  },
};
