import { sveltekit } from '@sveltejs/kit/vite';
import tailwindcss from '@tailwindcss/vite';
import { enhancedImages } from '@sveltejs/enhanced-img';
import { defineConfig } from 'vitest/config';

export default defineConfig(({ command, mode }) => {
  const backend = process.env.HAULARR_BACKEND_HOST;
  const demo = mode === 'demo' || (command === 'serve' && !backend);
  return {
    plugins: [tailwindcss(), enhancedImages(), sveltekit()],
    define: { 'import.meta.env.VITE_DEMO': JSON.stringify(String(demo)) },
    server: { proxy: backend ? { '/api': backend } : undefined },
    test: {
      passWithNoTests: true,
      include: ['tests/**/*.{test,spec}.{js,ts}'],
    },
  };
});
