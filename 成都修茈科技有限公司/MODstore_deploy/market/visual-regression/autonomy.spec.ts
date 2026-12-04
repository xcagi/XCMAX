import { test, expect } from '@playwright/test'
import { capture, isolate } from './capture'

// Fixed synthetic identity. The scenario never authorizes or mutates a real company.
const lifeState = {
  identity_id: 'visual-enterprise-xiaoc', scope: 'enterprise', owner_user_id: 1,
  revision: 4, level: 4, paused: false, stopped: false, state_version: 3,
  status: 'idle', mission: '验证自主任务界面', activity: null,
  goals: [], interests: [], self_model: {}, events: [], blockers: [],
  budget: { used_tokens: 0, reserved_tokens: 0, cycles: 0, exploration_tokens: 0 },
  policy: { daily_token_limit: 100, daily_cycle_limit: 1, exploration_percent: 0,
    wake_interval_seconds: 900, authorization_expires_at: null },
  updated_at: '2026-01-15T04:00:00Z', next_wake_at: null,
}

const touchTest = test.extend({ hasTouch: true })

for (const [width, height] of [[1440, 900], [375, 812]]) {
  const viewportTest = width === 375 ? touchTest : test
  viewportTest('market work activity remains available at viewport ' + width, async ({ page, baseURL }) => {
    await page.setViewportSize({ width, height })
    await isolate(page, baseURL!)
    const origin = new URL(baseURL!).origin
    await page.addInitScript(() => {
      localStorage.setItem('modstore_token', 'visual-synthetic')
      localStorage.setItem('xc_butler_consent', 'v1')
      sessionStorage.setItem('modstore_admin_digest_unlock_expires', '2027-01-01T00:00:00Z')
    })
    let lifeWrites = 0
    await page.route('**/api/**', route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (!url.pathname.startsWith('/api/')) return route.fallback()
      if (request.method() !== 'GET') {
        if (url.pathname === '/api/agent/butler/life') lifeWrites += 1
        return route.fulfill({ status: 403, json: { detail: 'visual read-only' } })
      }
      if (url.pathname === '/api/auth/me')
        return route.fulfill({ json: { id: 1, username: 'visual-admin', is_admin: true } })
      if (url.pathname === '/api/agent/butler/life')
        return route.fulfill({ json: lifeState })
      if (url.pathname === '/api/notifications')
        return route.fulfill({ json: { items: [], unread_count: 0 } })
      if (url.pathname === '/api/wallet/balance')
        return route.fulfill({ json: { balance: 0 } })
      return route.fulfill({ json: {} })
    })
    await page.goto('/admin/overview', { waitUntil: 'domcontentloaded' })
    const ball = page.getByRole('button', { name: '小C助理' })
    await expect(ball).toBeVisible({ timeout: 30000 })
    const balanceSuggestion = page.getByRole('status').filter({ hasText: '余额仅剩' })
    await expect(balanceSuggestion).toBeVisible()
    await ball.click()
    await expect(balanceSuggestion).toBeHidden()
    if (process.env.VISUAL_CAPTURE_SIDE !== 'baseline') {
      await expect(page.locator('[data-xiaoc-autonomy-trigger]')).toHaveCount(0)
    }
    await page.getByRole('button', { name: '工作动态' }).click()
    await page.getByRole('button', { name: '自主状态' }).click()
    await expect(page.getByRole('button', { name: '暂停自主活动' })).toBeVisible()
    await expect(page.getByRole('button', { name: '设置预算' })).toBeVisible()
    await capture(page, 'market-life-activity-' + width)
    expect(lifeWrites).toBe(0)
  })
}
