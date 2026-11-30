import { expect, type Locator, type Page } from '@playwright/test'
import { mkdirSync } from 'node:fs'
import { join } from 'node:path'

/** Preserve exact text assertions on both baseline textarea and native editor. */
export function readChatComposerText(input: Locator): Promise<string> {
  return input.evaluate(element => {
    if (element instanceof HTMLTextAreaElement || element instanceof HTMLInputElement) return element.value
    const lines = Array.from(element.childNodes)
    const text = lines.length && lines.every(line => line instanceof HTMLElement && line.matches('p.chat-grid-wrap'))
      ? lines.map(line => line.textContent ?? '').join('\n')
      : (element as HTMLElement).innerText
    return text.replace(/[\uFEFF\u200B]/g, '')
  })
}

export async function capture(page: Page, name: string, scale: 'css' | 'device' = 'css') {
  const dir = process.env.VISUAL_CAPTURE_DIR
  if (!dir) throw new Error('VISUAL_CAPTURE_DIR required; do not overwrite product evidence')
  mkdirSync(dir, { recursive: true })
  await page.evaluate(() => document.fonts.ready)
  const options = { animations: 'disabled', caret: 'hide', scale } as const
  // Capture only after a bounded settle window. Persistent movement still fails.
  let stable = false
  for (let attempt = 0; attempt < 12; attempt++) {
    const first = await page.screenshot(options)
    await page.waitForTimeout(120)
    const second = await page.screenshot({ ...options, path: join(dir, name + '.png') })
    if (first.equals(second)) { stable = true; break }
  }
  expect(stable, 'unstable screenshot after bounded settle: ' + name).toBe(true)
}

export async function isolate(page: Page, baseURL: string) {
  const origin = new URL(baseURL).origin
  await page.clock.setFixedTime(new Date('2026-01-15T04:00:00Z'))
  await page.route('**/*', route => new URL(route.request().url()).origin === origin
    ? route.continue() : route.abort('blockedbyclient'))
  await page.routeWebSocket('**/*', socket => socket.close())
}
