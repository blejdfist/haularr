import { defineConfig } from '@hey-api/openapi-ts';

export default defineConfig({
  input: './openapi.json',
  output: { path: 'src/lib/api/gen', tsConfigPath: null },
  plugins: [
    { name: '@hey-api/client-fetch', throwOnError: true },
    {
      name: '@hey-api/sdk',
      paramsStructure: 'flat',
      responseStyle: 'data',
      operations: { strategy: 'single', containerName: 'Sdk', nesting: 'operationId' },
    },
  ],
});
