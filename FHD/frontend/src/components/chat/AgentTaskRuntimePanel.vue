<template>
  <div class="agent-task-runtime">
    <div v-if="resultSummary" class="agent-result-summary">
      <strong>产出结果</strong>
      <p>{{ resultSummary }}</p>
    </div>
    <p v-else-if="statusHint" class="agent-task-status">{{ statusHint }}</p>
    <p v-if="artifactError" class="agent-task-error" role="alert">{{ artifactError }}</p>
    <AgentArtifactDownloadList :files="downloadableArtifacts" :scope="task.id" />
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import AgentArtifactDownloadList from './AgentArtifactDownloadList.vue'
import agentRunsApi, { type AgentArtifact, type AgentTaskSummary } from '@/api/agentRuns'
import { readAgentArtifactDownloads } from '@/utils/agentArtifactDownloads'
import { getAuthSessionEpoch } from '@/utils/authSessionCache'
import { readActiveModIdFromStorage } from '@/utils/chatStorageKeys'
import { productReadScopeKey } from '@/utils/productReadAccountScope'
import type { TaskItem } from '@/composables/useChatPersistence'

type AgentTaskPayload = {
  taskId?: string
  finalOutput?: Record<string, unknown>
  artifacts?: AgentArtifact[]
}

const props = defineProps<{ task: TaskItem; controlState?: unknown }>()
defineEmits<{ refresh: []; open: []; approve: []; retry: []; pause: []; resume: []; cancel: [] }>()

const payload = computed(() => (props.task.payload ?? {}) as AgentTaskPayload)
const taskId = computed(() => String(payload.value.taskId || '').trim())
const detailArtifacts = ref<AgentArtifact[]>([])
const artifactError = ref('')
let artifactEpoch = 0

const artifacts = computed<AgentArtifact[]>(() => {
  const own = Array.isArray(payload.value.artifacts) ? payload.value.artifacts : []
  return own.length ? own : detailArtifacts.value
})
const downloadableArtifacts = computed(() => readAgentArtifactDownloads(artifacts.value))

const statusHint = computed(() => {
  const labels: Record<string, string> = {
    queued: '排队中',
    running: '执行中',
    blocked: '等待处理',
    paused: '已暂停',
    failed: '执行失败',
    cancelled: '已取消',
    success: '任务已完成',
  }
  return labels[props.task.status] || ''
})

const resultSummary = computed(() => {
  const output = payload.value.finalOutput
  if (!output || typeof output !== 'object') return ''
  const businessResult = output.business_result && typeof output.business_result === 'object'
    ? (output.business_result as Record<string, unknown>)
    : null
  const projectedSummary = businessResult?.summary
  if (typeof projectedSummary === 'string' && projectedSummary.trim()) {
    const facts = businessResult?.facts && typeof businessResult.facts === 'object'
      ? (businessResult.facts as Record<string, unknown>)
      : {}
    const factLabels: Record<string, string> = {
      customer_id: '客户 ID',
      product_id: '产品 ID',
      material_id: '原材料 ID',
      order_id: '订单 ID',
      record_id: '记录 ID',
      request_no: '请求单号',
      order_number: '业务单号',
      doc_name: '文档',
      created: '新增',
      updated: '更新',
      count: '数量',
      total: '合计',
    }
    const renderedFacts = Object.entries(facts)
      .filter(([, value]) => value !== '' && value !== null && value !== undefined)
      .map(([key, value]) => `${factLabels[key] || key}：${String(value)}`)
    return [projectedSummary.trim(), ...renderedFacts].join('；').slice(0, 800)
  }
  const xiaoxResult = output.xiaox_result && typeof output.xiaox_result === 'object'
    ? (output.xiaox_result as Record<string, unknown>)
    : null
  const chatPayload = output.chat_payload && typeof output.chat_payload === 'object'
    ? (output.chat_payload as Record<string, unknown>)
    : null
  const candidates = [
    xiaoxResult?.output,
    chatPayload?.response,
    chatPayload?.message,
    output.response,
    output.message,
  ]
  const summary = candidates.find((value) => typeof value === 'string' && value.trim())
  return typeof summary === 'string' ? summary.trim().slice(0, 800) : ''
})

function artifactScopeKey(): string {
  return JSON.stringify([
    props.task.id,
    taskId.value,
    Array.isArray(payload.value.artifacts) ? payload.value.artifacts.length : 0,
    getAuthSessionEpoch(),
    productReadScopeKey(readActiveModIdFromStorage()),
  ])
}

function retireArtifacts(): void {
  artifactEpoch++
  detailArtifacts.value = []
  artifactError.value = ''
}

async function loadArtifacts(): Promise<void> {
  if (Array.isArray(payload.value.artifacts) && payload.value.artifacts.length) return
  const id = taskId.value
  if (!id) return
  const epoch = ++artifactEpoch
  const scope = artifactScopeKey()
  const isCurrent = () => epoch === artifactEpoch && scope === artifactScopeKey()
  try {
    const response = await agentRunsApi.getTask(id)
    if (!isCurrent()) return
    const data = response?.data as AgentTaskSummary | undefined
    const runs = [
      ...(Array.isArray(data?.runs) ? data.runs : []),
      ...(data?.active_run ? [data.active_run] : []),
    ]
    const found: AgentArtifact[] = []
    for (const run of runs) {
      for (const artifact of Array.isArray(run.artifacts) ? run.artifacts : []) found.push(artifact)
    }
    detailArtifacts.value = found
  } catch {
    if (isCurrent()) artifactError.value = '任务文件读取失败，请稍后重试。'
  }
}

watch(artifactScopeKey, () => {
  retireArtifacts()
  void loadArtifacts()
}, { immediate: true })
onBeforeUnmount(retireArtifacts)
</script>

<style scoped>
.agent-task-runtime {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 8px;
  padding: 9px;
  border: 1px solid #e2e8f0;
  border-radius: 7px;
  background: #f8fafc;
}
.agent-task-status,
.agent-task-error {
  margin: 0;
  font-size: 11px;
  color: #64748b;
}
.agent-task-error {
  color: #b91c1c;
}
.agent-result-summary {
  padding: 7px 8px;
  border-radius: 6px;
  background: #ecfdf5;
  color: #14532d;
  font-size: 11px;
}
.agent-result-summary p {
  margin: 3px 0 0;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
