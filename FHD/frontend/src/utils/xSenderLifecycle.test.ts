import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import XSender from 'x-sender'
import { XSender as VueXSender } from 'vue-element-plus-x'

describe('native XSender lifecycle', () => {
  const cleanup: Array<() => void> = []
  afterEach(() => {
    cleanup
      .splice(0)
      .reverse()
      .forEach((dispose) => dispose())
    vi.restoreAllMocks()
  })

  function create() {
    const container = document.createElement('div')
    document.body.appendChild(container)
    const sender = new XSender(container, { tipConfig: false, autoFocus: false })
    const destroy = sender.destroy.bind(sender)
    cleanup.push(() => {
      destroy()
      container.remove()
    })
    return { sender, container, destroy }
  }

  it('uses the locked native implementation in the original Vue wrapper and retires its pending reset', async () => {
    const container = document.createElement('div')
    document.body.appendChild(container)
    const changed = vi.fn()
    const wrapper = mount(VueXSender, { attachTo: container, props: { tipConfig: false, onChange: changed } })
    cleanup.push(() => {
      wrapper.unmount()
      container.remove()
    })
    expect(wrapper.vm.getPlugin()).toBe(XSender)
    const sender = wrapper.vm.getSender()!
    const pending = sender.reset({ chatNode: [[{ type: 'Write', text: '原 Vue 草稿' }]], clearHistory: true })
    wrapper.unmount()
    await expect(pending).resolves.toBeUndefined()
    await flushPromises()
    expect(changed).not.toHaveBeenCalled()
    expect(typeof sender.getText).toBe('undefined')
  })

  it('preserves live plain-text reset, line breaks, change events and the caret', async () => {
    const { sender } = create()
    const changed = vi.fn()
    sender.bus.on('native-test', XSender.EventSet.EVENT_COMMON_CHANGE, changed)
    await sender.reset({ chatNode: [[{ type: 'Write', text: '原草稿' }], [{ type: 'Write', text: '第二行' }]], clearHistory: true })
    expect(sender.getText()).toBe('原草稿\n第二行')
    expect(changed).toHaveBeenCalled()
    expect(sender.chatElement.richText.contains(document.getSelection()?.focusNode ?? null)).toBe(true)
    expect(document.getSelection()?.focusOffset).toBe('第二行'.length)
  })

  it('cancels an undispatched frame and settles its original promise', async () => {
    const { sender, destroy } = create()
    const callback = vi.fn()
    const cancel = vi.spyOn(globalThis, 'cancelAnimationFrame')
    const pending = sender.nextTick(callback)
    destroy()
    await expect(pending).resolves.toBeUndefined()
    expect(callback).not.toHaveBeenCalled()
    expect(cancel).toHaveBeenCalled()
  })

  it('settles a reset interrupted by unmount without publishing a late change', async () => {
    const { sender, container, destroy } = create()
    const changed = vi.fn()
    sender.bus.on('native-test', XSender.EventSet.EVENT_COMMON_CHANGE, changed)
    const pending = sender.reset({ chatNode: [[{ type: 'Write', text: '未提交草稿' }]], clearHistory: true })
    destroy()
    await expect(pending).resolves.toBeUndefined()
    expect(changed).not.toHaveBeenCalled()
    expect(container.childElementCount).toBe(0)
  })

  it('retires an input continuation when its original editor is destroyed', async () => {
    const { sender, destroy } = create()
    const changed = vi.fn()
    sender.bus.on('native-test', XSender.EventSet.EVENT_COMMON_CHANGE, changed)
    sender.chatElement.richText.focus()
    sender.chatElement.richText.dispatchEvent(new InputEvent('input', { bubbles: true, data: '中' }))
    const pending = sender.nextTick()
    destroy()
    await pending
    await flushPromises()
    expect(changed).not.toHaveBeenCalled()
  })

  it('does not resume a selected-text line break in a destroyed editor', async () => {
    const { sender, destroy } = create()
    await sender.reset({ chatNode: [[{ type: 'Write', text: '已选草稿' }]], clearHistory: true })
    sender.getSelection().selectAllChildren(sender.chatElement.richText)
    const pending = sender.setLineBreak()
    destroy()
    await expect(pending).resolves.toBeUndefined()
  })

  it('does not paste into an editor retired during selection deletion', async () => {
    const { sender, destroy } = create()
    await sender.reset({ chatNode: [[{ type: 'Write', text: '已选草稿' }]], clearHistory: true })
    sender.getSelection().selectAllChildren(sender.chatElement.richText)
    const event = new Event('paste', { bubbles: true, cancelable: true })
    Object.defineProperty(event, 'clipboardData', { value: { getData: (kind: string) => (kind === 'text/plain' ? '新草稿' : '') } })
    sender.chatElement.richText.dispatchEvent(event)
    const pending = sender.nextTick()
    destroy()
    await pending
    await flushPromises()
    expect(event.defaultPrevented).toBe(true)
  })

  it('removes the same capture-phase blur listener that the editor registered', async () => {
    const { sender, destroy } = create()
    await sender.reset({ chatNode: [[{ type: 'Write', text: '原草稿' }]], clearHistory: true })
    const input = sender.chatElement.richText
    const errors = vi.fn()
    window.addEventListener('error', errors)
    try {
      destroy()
      input.dispatchEvent(new Event('blur'))
      await flushPromises()
      expect(errors).not.toHaveBeenCalled()
    } finally {
      window.removeEventListener('error', errors)
    }
  })

  it('normalizes a browser-replaced grid before publishing native input', async () => {
    const { sender } = create()
    await sender.reset({ chatNode: [[{ type: 'Write', text: '旧草稿' }]], clearHistory: true })
    const editor = sender.chatElement.richText
    const grid = editor.firstElementChild as HTMLElement
    grid.textContent = 'warm startup'
    const selection = sender.getSelection()
    const range = document.createRange()
    range.selectNodeContents(grid)
    range.collapse(false)
    selection.removeAllRanges()
    selection.addRange(range)
    const unhandled = vi.fn()
    window.addEventListener('unhandledrejection', unhandled)
    try {
      editor.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: 'warm startup' }))
      await sender.nextTick()
      await flushPromises()
      expect(sender.getText()).toBe('warm startup')
      expect(grid.querySelector('[data-set-richtype="richWrite"]')).not.toBeNull()
      expect(unhandled).not.toHaveBeenCalled()
    } finally {
      window.removeEventListener('unhandledrejection', unhandled)
    }
  })

  it.each(['throw', 'reject'] as const)('propagates a live callback %s instead of swallowing it', async (mode) => {
    const { sender } = create()
    const failure = new Error('original callback failure')
    const pending = sender.nextTick(() => {
      if (mode === 'throw') throw failure
      return Promise.reject(failure)
    })
    await expect(pending).rejects.toBe(failure)
  })
})
