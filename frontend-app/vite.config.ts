import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', '');
  const allowedHosts = env.VITE_ALLOWED_HOSTS
    ? env.VITE_ALLOWED_HOSTS.split(',').map((host) => host.trim()).filter(Boolean)
    : undefined;

  return {
    plugins: [react()],
    server: {
      ...(allowedHosts ? { allowedHosts } : {}),
      proxy: {
        '/api': env.VITE_API_TARGET || 'http://127.0.0.1:8000',
      },
    },
  };
});
