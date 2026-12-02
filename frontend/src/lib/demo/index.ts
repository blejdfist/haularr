import { client } from '$lib/api/gen/client.gen';
import { demoFetch } from './router';
import { registerRoutes } from './routes';
import { store } from './store';

let ticker: ReturnType<typeof setInterval> | undefined;

/** Answer every /api request in the tab; nothing reaches the network. */
export function install(): void {
  registerRoutes();
  const realFetch = globalThis.fetch.bind(globalThis);
  globalThis.fetch = (input, init) => {
    const base = typeof location === 'undefined' ? 'http://localhost' : location.href;
    const url = new URL(typeof input === 'string' || input instanceof URL ? input : input.url, base);
    return url.pathname.startsWith('/api/') ? demoFetch(input, init) : realFetch(input, init);
  };
  client.setConfig({ fetch: demoFetch });
  ticker ??= setInterval(() => store.dispatch({ type: 'tick', now: Date.now() }), 1000);
}
