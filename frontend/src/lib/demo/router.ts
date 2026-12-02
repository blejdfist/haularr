export type Handler = (req: {
  method: string;
  params: Record<string, string>;
  query: URLSearchParams;
  body: unknown;
  token: string | null;
  signal?: AbortSignal;
}) => Response | Promise<Response>;

const routes: { method: string; pattern: RegExp; names: string[]; handler: Handler }[] = [];

/** Register a handler; `{name}` segments of the pattern become params. */
export function route(method: string, pattern: string, handler: Handler): void {
  const names: string[] = [];
  const source = pattern.replace(/\{(\w+)\}/g, (_, n) => {
    names.push(n);
    return '([^/]+)';
  });
  routes.push({ method, pattern: new RegExp(`^${source}$`), names, handler });
}

export function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

export function error(status: number, detail: string): Response {
  return json({ detail }, status);
}

export async function demoFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const base = typeof location === 'undefined' ? 'http://localhost' : location.href;
  const req = new Request(typeof input === 'string' || input instanceof URL ? new URL(input, base) : input, init);
  const url = new URL(req.url);
  const text = await req.text();
  const auth = req.headers.get('Authorization');
  for (const r of routes) {
    const m = r.method === req.method && r.pattern.exec(url.pathname);
    if (!m) continue;
    return r.handler({
      method: req.method,
      params: Object.fromEntries(r.names.map((n, i) => [n, decodeURIComponent(m[i + 1])])),
      query: url.searchParams,
      body: text ? JSON.parse(text) : undefined,
      token: auth?.startsWith('Bearer ') ? auth.slice(7) : null,
      signal: req.signal,
    });
  }
  return error(404, 'Not available in the demo');
}
