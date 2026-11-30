import { flushPromises, type VueWrapper } from '@vue/test-utils'
import { XSender } from 'vue-element-plus-x'

/** Exercise the real editor's model/change event, without assigning a Vue ref. */
export function replaceChatComposer(wrapper: VueWrapper, text: string): Promise<void> {
  const sender = wrapper.getComponent(XSender).vm.getSender()
  if (!sender) throw new Error('Native chat composer is not mounted')
  return sender.reset({
    clearHistory: true,
    chatNode: text.split('\n').map(text => [{ type: 'Write', text }]),
  })
}

export async function fillChatComposer(wrapper: VueWrapper, text: string): Promise<void> {
  await replaceChatComposer(wrapper, text)
  await flushPromises()
}

/** Read rendered paragraph text, including line breaks and empty final rows. */
export function chatComposerText(input: Element): string {
  if (input instanceof HTMLTextAreaElement || input instanceof HTMLInputElement) return input.value
  return Array.from(input.children, row => (row.textContent ?? '').replace(/[\uFEFF\u200B]/g, '')).join('\n')
}
