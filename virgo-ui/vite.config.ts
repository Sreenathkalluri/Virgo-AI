import react from '@vitejs/plugin-react';
import { setDefaultResultOrder } from 'node:dns';
import { defineConfig } from 'vite';

setDefaultResultOrder('ipv4first');

export default defineConfig({
  plugins: [react()],
  server: {
    host: 'localhost',
    port: 5713,
    strictPort: true,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
        rewrite: path => path.replace(/^\/api/, ''),
        configure: proxy => {
          proxy.on('proxyReq', request => {
            request.removeHeader('origin');
            request.removeHeader('sec-fetch-site');
          });
          proxy.on('error', (_error, _request, response) => {
            if ('writeHead' in response && !response.headersSent && !response.writableEnded) {
              response.writeHead(503, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
              response.end(JSON.stringify({ detail: 'The local API is temporarily unavailable. Please try again shortly.' }));
            }
          });
        },
      },
    },
  },
});
