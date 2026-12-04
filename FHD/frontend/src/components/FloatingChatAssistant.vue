<template>
  <div
    v-if="props.visible && (!externallyHidden || voiceCallActive)"
    ref="rootRef"
    class="floating-chat-root"
    :class="{ dragging: isDragging, 'floating-chat-root--desktop': props.desktopWindow }"
    :style="props.desktopWindow ? undefined : rootStyle"
  >
    <div v-if="props.desktopWindow && !isOpen" class="floating-chat-drag-handle" aria-hidden="true"></div>
    <button
      v-show="!props.desktopWindow || !isOpen"
      class="floating-chat-toggle"
      :class="{ 'floating-chat-toggle--admin': props.maleAvatar, 'floating-chat-toggle--calling': callOpen }"
      type="button"
      :aria-expanded="isOpen ? 'true' : 'false'"
      aria-controls="floating-chat-panel"
      aria-label="小C助理"
      title="小C助理"
      @pointerdown="onDragStart"
      @click="toggleOpen"
    >
      <span class="floating-chat-toggle-avatar" aria-hidden="true">
        <img :src="avatarUrl" alt="" draggable="false" width="42" height="42" decoding="async" />
      </span>
      <span
        v-if="callOpen"
        class="floating-chat-ball-actions"
        @pointerdown.stop
      >
        <span
          class="floating-chat-ball-action"
          role="button"
          tabindex="0"
          :title="callMuted ? '取消静音' : '静音'"
          :aria-label="callMuted ? '取消静音' : '静音'"
          @click.stop="toggleVoiceCallMute"
          @keydown.enter.prevent.stop="toggleVoiceCallMute"
          @keydown.space.prevent.stop="toggleVoiceCallMute"
        >
          <i class="fa" :class="callMuted ? 'fa-microphone' : 'fa-microphone-slash'" aria-hidden="true"></i>
        </span>
        <span
          class="floating-chat-ball-action"
          role="button"
          tabindex="0"
          :title="callSpeakerOn ? '关闭免提' : '开启免提'"
          :aria-label="callSpeakerOn ? '关闭免提' : '开启免提'"
          @click.stop="toggleVoiceCallSpeaker"
          @keydown.enter.prevent.stop="toggleVoiceCallSpeaker"
          @keydown.space.prevent.stop="toggleVoiceCallSpeaker"
        >
          <i class="fa" :class="callSpeakerOn ? 'fa-volume-up' : 'fa-volume-off'" aria-hidden="true"></i>
        </span>
        <span
          class="floating-chat-ball-action floating-chat-ball-action--hangup"
          role="button"
          tabindex="0"
          title="挂断"
          aria-label="挂断"
          @click.stop="hangUpVoiceCall"
          @keydown.enter.prevent.stop="hangUpVoiceCall"
          @keydown.space.prevent.stop="hangUpVoiceCall"
        >
          <i class="fa fa-phone" aria-hidden="true"></i>
        </span>
      </span>
      <span v-else class="floating-chat-toggle-label">小C助理</span>
    </button>
    <button
      v-if="props.desktopWindow && !isOpen"
      class="floating-chat-call-entry floating-chat-desktop-phone"
      type="button"
      aria-label="语音通话"
      title="语音通话"
      @click="startCallFromEntry"
    >
      <i class="fa fa-phone" aria-hidden="true"></i>
    </button>

    <div
      v-if="isOpen"
      id="floating-chat-panel"
      class="floating-chat-panel"
      role="dialog"
      aria-modal="false"
      aria-labelledby="floating-chat-title"
    >
      <div class="floating-chat-header" @pointerdown="onDragStart">
        <div class="floating-chat-title-wrap">
          <div id="floating-chat-title" class="floating-chat-title">{{ callOpen ? '语音通话' : '小C助理' }}</div>
          <div v-if="callOpen" class="floating-chat-call-meta">{{ callDurationText }} · {{ callStatusText }}</div>
        </div>
        <button
          v-if="!callOpen"
          class="floating-chat-call-entry"
          type="button"
          aria-label="语音通话"
          title="语音通话"
          @click="startCallFromEntry"
        >
          <i class="fa fa-phone" aria-hidden="true"></i>
          <span class="floating-chat-call-entry-label">语音通话</span>
        </button>
        <slot v-if="!callOpen" name="tools" />
        <button
          v-if="props.desktopWindow"
          class="floating-chat-call-entry"
          type="button"
          :aria-label="openDesktopMainLabel"
          :title="openDesktopMainLabel"
          @click="openDesktopMain"
        >
          <i class="fa fa-external-link" aria-hidden="true"></i>
          <span v-if="callOpen" class="floating-chat-call-entry-label">结束通话并返回</span>
        </button>
        <button
          class="floating-chat-close"
          type="button"
          :aria-label="props.desktopWindow ? (callOpen ? '结束通话并收起' : '收起') : '关闭'"
          @click="closeFloatingChatPanel"
        >×</button>
      </div>

      <div v-if="callOpen" class="floating-chat-call">
        <div class="floating-chat-call-stage" role="status" aria-live="polite">{{ callStatusText }}</div>
        <div class="floating-chat-call-captions">
          <div v-if="callPartialText && !callHeardText" class="floating-chat-call-caption user partial">
            识别中：{{ callPartialText }}
          </div>
          <div v-if="callHeardText" class="floating-chat-call-caption user">你说：{{ callHeardText }}</div>
          <div v-if="callReplyText" class="floating-chat-call-caption ai">小C：{{ callReplyText }}</div>
          <div v-if="callErrorText" class="floating-chat-call-caption error" role="alert">{{ callErrorText }}</div>
          <p v-if="!callHeardText && !callReplyText && !callErrorText && !callPartialText" class="floating-chat-call-hint">
            请直接说话，小C 会自动回答。
          </p>
        </div>
        <div v-if="callNoticeText" class="floating-chat-call-notice" role="status">{{ callNoticeText }}</div>
        <div class="floating-chat-call-actions">
          <button
            type="button"
            class="floating-chat-call-action"
            :disabled="!callSpeakerOn"
            @click="toggleVoiceCallSpeechPause"
          >
            <i class="fa" :class="callSpeechPaused ? 'fa-play' : 'fa-pause'" aria-hidden="true"></i>
            {{ callSpeechPaused ? '继续朗读' : '暂停朗读' }}
          </button>
          <template v-if="props.desktopWindow">
            <button type="button" class="floating-chat-call-action" @click="toggleVoiceCallMute">
              <i class="fa" :class="callMuted ? 'fa-microphone' : 'fa-microphone-slash'" aria-hidden="true"></i>
              {{ callMuted ? '取消静音' : '静音' }}
            </button>
            <button type="button" class="floating-chat-call-action" @click="toggleVoiceCallSpeaker">
              <i class="fa" :class="callSpeakerOn ? 'fa-volume-up' : 'fa-volume-off'" aria-hidden="true"></i>
              {{ callSpeakerOn ? '关闭免提' : '开启免提' }}
            </button>
            <button type="button" class="floating-chat-call-action floating-chat-call-action--hangup" @click="hangUpVoiceCall">
              <i class="fa fa-phone" aria-hidden="true"></i>
              挂断
            </button>
          </template>
        </div>
        <details class="floating-chat-call-settings">
          <summary>语音设置</summary>
          <label class="floating-chat-call-setting">
            <span>判停阈值</span>
            <input
              type="range"
              min="30"
              max="80"
              step="5"
              :value="Math.round(voiceTurnSettings.smartTurnThreshold * 100)"
              @input="setTurnThreshold"
            />
            <em>{{ Math.round(voiceTurnSettings.smartTurnThreshold * 100) }}%</em>
          </label>
          <label class="floating-chat-call-setting">
            <span>最长等待</span>
            <input
              type="number"
              min="2"
              max="20"
              step="1"
              :value="Math.round(voiceTurnSettings.pendingMaxMs / 1000)"
              @change="setPendingSeconds"
            />
            <em>秒</em>
          </label>
          <label class="floating-chat-call-setting floating-chat-call-setting--check">
            <input type="checkbox" :checked="voiceTurnSettings.adaptive" @change="setAdaptive" />
            <span>按麦克风噪声自适应</span>
          </label>
          <p class="floating-chat-call-settings__hint">阈值越低越容易结束本轮；环境噪声大时会自动放宽。</p>
        </details>
      </div>

      <div v-else ref="messageListRef" class="floating-chat-messages" @scroll.passive="onMessageScroll">
        <div v-for="(msg, idx) in visibleMessages" :key="`${idx}-${msg.time}`" class="floating-chat-message" :class="msg.role">
          <div class="floating-chat-bubble">
            <MessageBody
              v-if="msg.role === 'ai'"
              :content="aiMarkdownSourceFromContent(msg.content)"
              :streaming="isStreamingReply && idx === visibleMessages.length - 1"
            />
            <div v-else v-html="sanitizeChatBubbleHtml(msg.content)"></div>
          </div>
          <div class="floating-chat-time">{{ msg.time }}</div>
        </div>
        <div v-if="activeIsLoading && !isStreamingReply" class="floating-chat-message ai" role="status" aria-live="polite">
          <div class="floating-chat-bubble">{{ loadingProgressText }}</div>
        </div>
      </div>

      <form v-if="!callOpen" class="floating-chat-input-row" @submit.prevent="submitMessage">
        <textarea
          v-model="draft"
          class="floating-chat-input"
          rows="2"
          placeholder="输入消息..."
          :disabled="activeIsLoading"
          @compositionstart="composerIme.compositionStart"
          @compositionend="composerIme.compositionEnd"
          @keydown.enter.exact="handleComposerEnter"
        ></textarea>
        <button class="floating-chat-send" type="submit" :disabled="!draft || activeIsLoading">发送</button>
      </form>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch, watchEffect } from 'vue'
import { useChatView } from '@/composables/useChatView'
import type { ChatMessage } from '@/composables/useChatMessages'
import { useVoiceCall } from '@/composables/useVoiceCall'
import { requestVoiceCallStart, voiceCallActive, voiceChatBridge } from '@/composables/voiceCallHost'
import { saveVoiceTurnSettings, voiceTurnSettings } from '@/composables/voiceTurnSettings'
import { publicAssetUrl } from '@/utils/publicAssetUrl'
import { sanitizeChatBubbleHtml } from '@/utils/sanitizeHtml'
import { aiMarkdownSourceFromContent } from '@/utils/chatBubbleDisplay'
import { createChatComposerImeGuard } from '@/utils/chatComposerIme'
import MessageBody from '@/components/chat/MessageBody.vue'
import { readAiSessionIdFromStorage, writeAiSessionIdToStorage } from '@/utils/chatStorageKeys'

const props = defineProps({
  desktopWindow: Boolean,
  visible: {
    type: Boolean,
    default: true,
  },
  /** 管理端（含其登录入口）使用男版；桌面端和客户端使用女版。 */
  maleAvatar: {
    type: Boolean,
    default: false,
  },
  /** 非智能对话页发起通话时展开面板；智能对话页只在悬浮球内通话。 */
  expandCallPanel: {
    type: Boolean,
    default: true,
  },
})

const avatarUrl = computed(() =>
  publicAssetUrl(props.maleAvatar ? 'ai-butler-male-avatar-v1.jpg' : 'ai-butler-female-avatar-v1.png'),
)

function generateSessionId(): string {
  return Date.now().toString(36) + Math.random().toString(36).slice(2)
}

const storedSessionId = readAiSessionIdFromStorage()
const currentSessionId = ref(storedSessionId || generateSessionId())
if (!storedSessionId) {
  writeAiSessionIdToStorage(currentSessionId.value)
}

const desktop = props.desktopWindow ? window.xcagiDesktopAssistant : undefined
const isOpen = ref(false)
const externallyHidden = ref(false)
const draft = ref('')
const composerIme = createChatComposerImeGuard()
const messageListRef = ref<HTMLElement | null>(null)
const followingLatest = ref(true)
const rootRef = ref<HTMLElement | null>(null)
const rootLeft = ref(0)
const rootTop = ref(0)
const isDragging = ref(false)
const hasDraggedSincePointerDown = ref(false)
const suppressNextToggleClick = ref(false)
/** 发起通话时是否展开面板：智能对话页只在悬浮球内通话。 */
const expandPanelOnCall = ref(true)
const dragPointerId = ref<number | null>(null)
const dragStartClientX = ref(0)
const dragStartClientY = ref(0)
const dragStartLeft = ref(0)
const dragStartTop = ref(0)
const DRAG_THRESHOLD_PX = 4
const EDGE_PADDING_PX = 8
const ROOT_MARGIN_PX = 22

const { messages, isLoading, isStreamingReply, loadingProgressText, sendMessage, syncSessionMessages } = useChatView({
  sessionId: currentSessionId,
})

/** 语音判停设置：阈值与挂起上限可按环境调整并持久化。 */
function setTurnThreshold(event: Event) {
  saveVoiceTurnSettings({ smartTurnThreshold: Number((event.target as HTMLInputElement).value) / 100 })
}
function setPendingSeconds(event: Event) {
  saveVoiceTurnSettings({ pendingMaxMs: Number((event.target as HTMLInputElement).value) * 1000 })
}
function setAdaptive(event: Event) {
  saveVoiceTurnSettings({ adaptive: (event.target as HTMLInputElement).checked })
}

/** 通话轮优先复用智能对话页的消息与发送通道，保证语音对话直接出现在当前对话里。 */
const voiceBridgeMessages = ref<ChatMessage[]>([])
watchEffect(() => {
  voiceBridgeMessages.value = voiceChatBridge.value?.messages?.value ?? messages.value
})
const sendVoiceMessage = (text: string) =>
  voiceChatBridge.value?.send ? voiceChatBridge.value.send(text) : sendMessage(text)
/** 悬浮窗与智能对话页共用同一份消息源（通话轮直接写进当前对话列表）。 */
const activeMessages = computed(() => voiceBridgeMessages.value)
const activeIsLoading = computed(() => voiceChatBridge.value?.isLoading?.value ?? isLoading.value)

/** 语音通话：复用当前悬浮窗会话的发送与消息流，界面留在悬浮窗内。 */
const {
  open: callOpen,
  durationText: callDurationText,
  statusText: callStatusText,
  heardText: callHeardText,
  partialText: callPartialText,
  replyText: callReplyText,
  errorText: callErrorText,
  noticeText: callNoticeText,
  muted: callMuted,
  speakerOn: callSpeakerOn,
  speechPaused: callSpeechPaused,
  start: startVoiceCall,
  hangUp: hangUpVoiceCall,
  toggleMute: toggleVoiceCallMute,
  toggleSpeaker: toggleVoiceCallSpeaker,
  toggleSpeechPause: toggleVoiceCallSpeechPause,
} = useVoiceCall({
  sendMessage: sendVoiceMessage,
  messages: voiceBridgeMessages,
  title: '小C助理',
  // 语音轮失败时先回读服务端会话，确认是否其实已经成功。
  refreshMessages: async () => { await syncSessionMessages() },
})

const visibleMessages = computed(() => activeMessages.value.slice(-20))
const rootStyle = computed(() => ({
  left: `${rootLeft.value}px`,
  top: `${rootTop.value}px`,
}))

const closeFloatingChatPanel = () => {
  if (callOpen.value) hangUpVoiceCall()
  isOpen.value = false
}

const suppressFloatingChatPanel = () => {
  if (callOpen.value) hangUpVoiceCall()
  isOpen.value = false
  externallyHidden.value = true
}

/** 悬浮窗内入口只发起点话，实际通话由 'xcagi:start-voice-call' 统一开启。 */
const startCallFromEntry = () => {
  expandPanelOnCall.value = true
  isOpen.value = true
  requestVoiceCallStart()
}

const onStartVoiceCallRequest = (event?: Event) => {
  const detail = (event as CustomEvent<{ expandPanel?: boolean }> | undefined)?.detail
  expandPanelOnCall.value = props.desktopWindow || (props.expandCallPanel && detail?.expandPanel !== false)
  isOpen.value = expandPanelOnCall.value
  startVoiceCall()
}

const restoreFloatingChatPanel = () => {
  externallyHidden.value = false
  void placeRootToBottomRight()
}

const clamp = (value: number, min: number, max: number) => Math.min(max, Math.max(min, value))

const clampRootPosition = (left: number, top: number) => {
  const root = rootRef.value
  if (!root) {
    return { left, top }
  }
  const rect = root.getBoundingClientRect()
  const maxLeft = Math.max(EDGE_PADDING_PX, window.innerWidth - rect.width - EDGE_PADDING_PX)
  const maxTop = Math.max(EDGE_PADDING_PX, window.innerHeight - rect.height - EDGE_PADDING_PX)
  return {
    left: clamp(left, EDGE_PADDING_PX, maxLeft),
    top: clamp(top, EDGE_PADDING_PX, maxTop),
  }
}

const placeRootToBottomRight = async () => {
  if (desktop) return
  await nextTick()
  const root = rootRef.value
  if (!root) return
  const rect = root.getBoundingClientRect()
  rootLeft.value = Math.max(EDGE_PADDING_PX, window.innerWidth - rect.width - ROOT_MARGIN_PX)
  rootTop.value = Math.max(EDGE_PADDING_PX, window.innerHeight - rect.height - ROOT_MARGIN_PX)
}

const keepRootInViewport = () => {
  if (desktop) return
  const normalized = clampRootPosition(rootLeft.value, rootTop.value)
  rootLeft.value = normalized.left
  rootTop.value = normalized.top
}

const onWindowResize = () => {
  if (isOpen.value) {
    void ensurePanelInViewport()
    return
  }
  keepRootInViewport()
}

/** 展开面板/通话时保证整块面板（含底部静音、免提、挂断）落在视口内。 */
const ensurePanelInViewport = async () => {
  if (desktop) return
  await nextTick()
  const root = rootRef.value
  const panel = root?.querySelector('.floating-chat-panel') as HTMLElement | null
  if (!root || !panel) return
  const margin = 8
  const panelRect = panel.getBoundingClientRect()
  if (panelRect.top < margin) {
    rootTop.value = clamp(
      rootTop.value + (margin - panelRect.top),
      EDGE_PADDING_PX,
      Math.max(EDGE_PADDING_PX, window.innerHeight - root.offsetHeight - margin),
    )
  }
  const nextRect = panel.getBoundingClientRect()
  if (nextRect.top < margin) {
    await placeRootToBottomRight()
  }
}

const handleComposerEnter = (event: KeyboardEvent) => {
  if (composerIme.shouldSuppressEnter(event)) return
  event.preventDefault()
  void submitMessage()
}

const onMessageScroll = () => {
  const el = messageListRef.value
  if (el) followingLatest.value = el.scrollHeight - el.scrollTop - el.clientHeight <= 48
}

const scrollToBottom = async (force = false) => {
  if (force) followingLatest.value = true
  await nextTick()
  const el = messageListRef.value
  if (!el || !followingLatest.value) return
  el.scrollTop = el.scrollHeight
}

/** 通话中按页面切换面板展开态：智能对话页收起，其它页面展开。 */
const syncCallPanelVisibility = () => {
  if (expandPanelOnCall.value) {
    isOpen.value = true
    void ensurePanelInViewport()
    return
  }
  isOpen.value = false
  void nextTick(() => keepRootInViewport())
}

const toggleOpen = async () => {
  if (suppressNextToggleClick.value) {
    suppressNextToggleClick.value = false
    return
  }
  // 通话中不收起面板，否则静音/挂断按钮会一起消失。
  if (callOpen.value && isOpen.value) return
  isOpen.value = !isOpen.value
  if (isOpen.value) {
    await scrollToBottom(true)
    keepRootInViewport()
  }
}

const onDragStart = (event: PointerEvent) => {
  if (event.button !== 0) return
  if (!props.visible) return
  const eventTarget = event.target as HTMLElement | null
  const target = event.currentTarget as HTMLElement | null
  const button = eventTarget?.closest('button')
  if (!target || (button && button !== target)) return
  dragPointerId.value = event.pointerId
  dragStartClientX.value = desktop ? event.screenX : event.clientX
  dragStartClientY.value = desktop ? event.screenY : event.clientY
  dragStartLeft.value = desktop ? window.screenX : rootLeft.value
  dragStartTop.value = desktop ? window.screenY : rootTop.value
  isDragging.value = false
  hasDraggedSincePointerDown.value = false
  if (desktop) suppressNextToggleClick.value = false
  target.setPointerCapture(event.pointerId)
  target.addEventListener('pointermove', onDragMove)
  target.addEventListener('pointerup', onDragEnd)
  target.addEventListener('pointercancel', onDragEnd)
}

const onDragMove = (event: PointerEvent) => {
  if (dragPointerId.value !== event.pointerId) return
  const deltaX = (desktop ? event.screenX : event.clientX) - dragStartClientX.value
  const deltaY = (desktop ? event.screenY : event.clientY) - dragStartClientY.value
  if (!hasDraggedSincePointerDown.value) {
    const distance = Math.hypot(deltaX, deltaY)
    if (distance < DRAG_THRESHOLD_PX) return
    hasDraggedSincePointerDown.value = true
    isDragging.value = true
  }
  if (desktop) {
    void desktop.moveWindow(dragStartLeft.value + deltaX, dragStartTop.value + deltaY).catch(() => undefined)
    return
  }
  const normalized = clampRootPosition(dragStartLeft.value + deltaX, dragStartTop.value + deltaY)
  rootLeft.value = normalized.left
  rootTop.value = normalized.top
}

const onDragEnd = (event: PointerEvent) => {
  const target = event.currentTarget as HTMLElement | null
  if (target) {
    target.removeEventListener('pointermove', onDragMove)
    target.removeEventListener('pointerup', onDragEnd)
    target.removeEventListener('pointercancel', onDragEnd)
    if (dragPointerId.value !== null && target.hasPointerCapture(dragPointerId.value)) {
      target.releasePointerCapture(dragPointerId.value)
    }
  }
  if (hasDraggedSincePointerDown.value) {
    suppressNextToggleClick.value = true
  }
  dragPointerId.value = null
  isDragging.value = false
  hasDraggedSincePointerDown.value = false
}

const submitMessage = async () => {
  if (composerIme.composing) return
  const text = draft.value.trim()
  if (!text || activeIsLoading.value) return
  draft.value = ''
  followingLatest.value = true
  await sendVoiceMessage(text)
  await scrollToBottom()
}

watch(
  [() => activeMessages.value.length, () => activeMessages.value.at(-1)?.content, loadingProgressText, activeIsLoading, isStreamingReply],
  () => {
    if (isOpen.value) void scrollToBottom()
  },
)
watch(messageListRef, () => { if (isOpen.value) void scrollToBottom() })

watch(
  () => props.visible,
  (visibleNow) => {
    if (visibleNow) void placeRootToBottomRight()
  },
)

const openDesktopMainLabel = computed(() =>
  callOpen.value ? '结束通话并打开 XCAGI 主窗口' : '打开 XCAGI 主窗口',
)
const openDesktopMain = () => {
  if (callOpen.value) hangUpVoiceCall()
  void desktop?.openMain().catch(() => undefined)
}

const desktopSessionSyncPending = ref(false)
const syncDesktopSession = () => {
  if (isLoading.value || !desktopSessionSyncPending.value) return
  desktopSessionSyncPending.value = false
  const nextSessionId = readAiSessionIdFromStorage()
  if (nextSessionId && nextSessionId !== currentSessionId.value) {
    draft.value = ''
    currentSessionId.value = nextSessionId
    if (isOpen.value) void syncSessionMessages().catch(() => undefined)
  }
}

const resetDesktopPanel = () => {
  closeFloatingChatPanel()
  desktopSessionSyncPending.value = true
  syncDesktopSession()
}
watch(isLoading, syncDesktopSession)

defineExpose({ resetDesktopPanel })

watch(isOpen, (openNow) => {
  if (desktop) {
    void desktop.setExpanded(openNow).catch(() => { if (openNow) closeFloatingChatPanel() })
    if (openNow) void syncSessionMessages().catch(() => undefined)
    return
  }
  if (openNow) void ensurePanelInViewport()
  else keepRootInViewport()
})

watch(callOpen, (active) => {
  voiceCallActive.value = active
  if (active) {
    expandPanelOnCall.value = props.desktopWindow || props.expandCallPanel
    syncCallPanelVisibility()
  }
})

watch(
  () => props.expandCallPanel,
  () => {
    if (!callOpen.value) return
    expandPanelOnCall.value = props.desktopWindow || props.expandCallPanel
    syncCallPanelVisibility()
  },
)

let unsubscribeDesktopHide: (() => void) | undefined
function onDesktopVisibilityChange() {
  if (document.hidden) closeFloatingChatPanel()
}

onMounted(() => {
  if (desktop) {
    unsubscribeDesktopHide = desktop.onHide?.(closeFloatingChatPanel)
    document.addEventListener('visibilitychange', onDesktopVisibilityChange)
  }
  void placeRootToBottomRight()
  window.addEventListener('resize', onWindowResize)
  window.addEventListener('xcagi:close-floating-chat', closeFloatingChatPanel)
  window.addEventListener('xcagi:close-assistant-float', closeFloatingChatPanel)
  window.addEventListener('xcagi:suppress-floating-chat', suppressFloatingChatPanel)
  window.addEventListener('xcagi:restore-floating-chat', restoreFloatingChatPanel)
  window.addEventListener('xcagi:start-voice-call', onStartVoiceCallRequest)
})

onBeforeUnmount(() => {
  unsubscribeDesktopHide?.()
  document.removeEventListener('visibilitychange', onDesktopVisibilityChange)
  hangUpVoiceCall()
  voiceCallActive.value = false
  window.removeEventListener('resize', onWindowResize)
  window.removeEventListener('xcagi:close-floating-chat', closeFloatingChatPanel)
  window.removeEventListener('xcagi:close-assistant-float', closeFloatingChatPanel)
  window.removeEventListener('xcagi:suppress-floating-chat', suppressFloatingChatPanel)
  window.removeEventListener('xcagi:restore-floating-chat', restoreFloatingChatPanel)
  window.removeEventListener('xcagi:start-voice-call', onStartVoiceCallRequest)
})
</script>

<style scoped src="./FloatingChatAssistant.css"></style>
