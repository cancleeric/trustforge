import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import { applyReducedMotionAttribute } from './lib/useReducedMotion'

// N63：低動態偏好在 render 之前先套上，避免第一幀先動起來再被關掉。
applyReducedMotionAttribute()

// The manual production surface must never mount the legacy dashboard: its
// startup effects poll application/worker endpoints that are intentionally off.
const entry = import.meta.env.VITE_TRUSTFORGE_MODE === 'manual'
  ? import('./manual-entry.tsx')
  : import('./App.tsx')

void entry.then(({ default: Entry }) => {
  createRoot(document.getElementById('root')!).render(
    <StrictMode><Entry /></StrictMode>,
  )
})
