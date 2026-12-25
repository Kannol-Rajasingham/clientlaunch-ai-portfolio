import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv } from 'vite'
import { resolveAuthConfig, resolveHealthConfig } from './src/api/config.ts'

declare global {
  interface ImportMeta { readonly dirname: string }
}

const frontendDir = import.meta.dirname

export default defineConfig(({ command, mode }) => {
  const env = loadEnv(mode, frontendDir, 'VITE_')
  const health = resolveHealthConfig(env, command === 'build')
  return {
    root: frontendDir,
    plugins: [react()],
    envPrefix: [],
    define: {
      __HEALTH_CONFIG__: JSON.stringify(health),
      __AUTH_CONFIG__: JSON.stringify(resolveAuthConfig(env, command === 'build')),
    },
  }
})
