export async function init() {
  if (import.meta.env.VITE_DEMO === 'true') (await import('$lib/demo')).install();
}
