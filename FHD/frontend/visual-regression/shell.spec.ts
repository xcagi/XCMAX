import { test, expect } from '@playwright/test'
import { installStartupReadinessMocks } from '../e2e/startup-readiness-fixture'
import { capture, isolate } from './capture'

for (const [width, height] of [[1440, 900], [1024, 768]]) {
  test('desktop shell ' + width, async ({ page, baseURL }) => {
    await page.setViewportSize({ width, height })
    await isolate(page, baseURL!)
    await installStartupReadinessMocks(page)
    await page.goto('/', { waitUntil: 'domcontentloaded' })
    await expect(page.locator('.app-shell.is-ready')).toBeVisible({ timeout: 30000 })
    await expect(page.getByTestId('startup-readiness')).toHaveCount(0)
    const composer = page.locator('#messageInput')
    const readComposerText = () => composer.evaluate(element => {
      const lines = Array.from(element.childNodes)
      // XSender renders logical lines as paragraphs; innerText doubles their separators.
      const text = lines.length && lines.every(line => line instanceof HTMLElement && line.matches('p.chat-grid-wrap'))
        ? lines.map(line => line.textContent ?? '').join('\n')
        : (element as HTMLElement).innerText
      return text.replace(/[\uFEFF\u200B]/g, '')
    })
    await expect(composer).toBeVisible()
    await capture(page, 'shell-empty-' + width)
    await composer.fill('请整理本周订单与库存')
    await expect.poll(readComposerText).toBe('请整理本周订单与库存')
    await capture(page, 'shell-draft-' + width)
    await composer.fill('请整理本周订单\n核对库存差异\n列出待审批事项')
    await expect.poll(readComposerText).toBe('请整理本周订单\n核对库存差异\n列出待审批事项')
    await capture(page, 'shell-multiline-draft-' + width)
    await page.getByRole('button', { name: '系统设置', exact: true }).first().click()
    await expect(page.locator('#view-settings')).toBeVisible()
    await capture(page, 'shell-settings-' + width)
  })
}
