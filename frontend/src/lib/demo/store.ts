import { reduce, type Action } from './reducer';
import { seed } from './seed';
import type { DemoState } from './state';

type Listener = (prev: DemoState, next: DemoState) => void;

let state: DemoState | null = null;
const listeners = new Set<Listener>();

const get = () => (state ??= seed(Date.now()));

export const store = {
  get,
  dispatch(action: Action): DemoState {
    const prev = get();
    state = reduce(prev, action);
    listeners.forEach((fn) => fn(prev, state!));
    return state;
  },
  listen(fn: Listener): () => void {
    listeners.add(fn);
    return () => listeners.delete(fn);
  },
  listenerCount: () => listeners.size,
  reset(now: number): void {
    state = seed(now);
  },
};
