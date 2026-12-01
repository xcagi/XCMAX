import { beforeEach, describe, expect, it } from 'vitest'
import { useApprovalMode } from './useApprovalMode'

describe('useApprovalMode', () => {
  beforeEach(() => {
    const { setEnabled, setMode } = useApprovalMode()
    setEnabled(false)
    setMode('manual')
  })

  it('defaults to disabled manual mode', () => {
    const { state } = useApprovalMode()
    expect(state.enabled).toBe(false)
    expect(state.mode).toBe('manual')
  })

  it('setEnabled toggles enabled', () => {
    const { state, setEnabled } = useApprovalMode()
    setEnabled(true)
    expect(state.enabled).toBe(true)
  })

  it('setMode switches to auto and full', () => {
    const { state, setMode } = useApprovalMode()
    setMode('auto')
    expect(state.mode).toBe('auto')
    setMode('full')
    expect(state.mode).toBe('full')
  })

  it('reads persisted enabled/mode from localStorage on fresh module load', async () => {
    localStorage.setItem('xcagi_chat_approval_mode', JSON.stringify({ enabled: true, mode: 'full' }))
    const { vi } = await import('vitest')
    vi.resetModules()
    const mod = await import('./useApprovalMode')
    expect(mod.useApprovalMode().state).toEqual({ enabled: true, mode: 'full' })

    localStorage.setItem('xcagi_chat_approval_mode', JSON.stringify({ enabled: false, mode: 'auto' }))
    vi.resetModules()
    const modAuto = await import('./useApprovalMode')
    expect(modAuto.useApprovalMode().state).toEqual({ enabled: false, mode: 'auto' })

    localStorage.setItem('xcagi_chat_approval_mode', '{invalid-json')
    vi.resetModules()
    const modFallback = await import('./useApprovalMode')
    expect(modFallback.useApprovalMode().state).toEqual({ enabled: false, mode: 'manual' })
  })
})