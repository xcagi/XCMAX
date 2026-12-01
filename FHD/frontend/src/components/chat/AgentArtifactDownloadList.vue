<template>
  <div v-if="files.length" class="agent-artifact-downloads" aria-label="任务文件">
    <div v-for="file in files" :key="artifactIdentity(file)" class="agent-artifact-file">
      <FileTypeIcon :name="file.name" :size="16" />
      <span class="agent-artifact-name" :title="file.name">{{ file.name }}</span>
      <button
        type="button"
        class="btn btn-secondary btn-sm"
        :disabled="Boolean(busyId)"
        @click.stop="preview(file)"
      >{{ previewId === artifactIdentity(file) ? '预览中…' : '预览' }}</button>
      <button
        type="button"
        class="btn btn-primary btn-sm agent-artifact-download"
        :disabled="Boolean(busyId)"
        @click.stop="download(file)"
      >{{ downloadId === artifactIdentity(file) ? '下载中…' : '下载' }}</button>
    </div>
    <p v-if="downloadError" role="alert">{{ downloadError }}</p>
    <p v-if="downloadMessage" class="agent-download-result" role="status" aria-live="polite">{{ downloadMessage }}</p>
    <div v-if="previewVisible" class="agent-preview-mask" role="dialog" aria-modal="true" @click.self="closePreview">
      <div class="agent-preview-dialog">
        <header class="agent-preview-head">
          <strong>{{ previewName }}</strong>
          <button type="button" class="agent-preview-close" aria-label="关闭预览" @click="closePreview">×</button>
        </header>
        <div v-if="previewLoading" class="agent-preview-note">正在加载预览…</div>
        <div v-else-if="previewError" class="agent-preview-note" role="alert">{{ previewError }}</div>
        <template v-else-if="previewSheets.length">
          <div v-if="previewSheets.length > 1" class="agent-preview-tabs">
            <button
              v-for="(sheet, index) in previewSheets"
              :key="sheet.name"
              type="button"
              :class="{ active: index === activeSheet }"
              @click="activeSheet = index"
            >{{ sheet.name }}</button>
          </div>
          <div class="agent-preview-scroll">
            <table>
              <tbody>
                <tr v-for="(row, rowIndex) in activeRows" :key="rowIndex">
                  <td v-for="(cell, cellIndex) in row" :key="cellIndex">{{ cell }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>
        <pre v-else-if="previewText" class="agent-preview-text">{{ previewText }}</pre>
        <div v-else class="agent-preview-note">文件内容为空。</div>
        <footer class="agent-preview-foot">
          <button
            v-if="previewFile"
            type="button"
            class="btn btn-primary btn-sm"
            :disabled="Boolean(busyId)"
            @click="download(previewFile)"
          >下载文件</button>
        </footer>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import FileTypeIcon from '@/components/common/FileTypeIcon.vue'
import agentRunsApi from '@/api/agentRuns'
import { downloadBlob } from '@/utils'
import { ArtifactDownloadIntegrityError, verifiedArtifactDownload, type AgentArtifactDownload } from '@/utils/agentArtifactDownloads'
import { getAuthSessionEpoch } from '@/utils/authSessionCache'
import { readActiveModIdFromStorage } from '@/utils/chatStorageKeys'
import { productReadScopeKey } from '@/utils/productReadAccountScope'

const props = defineProps<{ files: AgentArtifactDownload[]; scope: string }>()
const busyId = ref('')
const downloadId = ref('')
const downloadError = ref('')
const downloadMessage = ref('')
const previewId = ref('')
const previewVisible = ref(false)
const previewName = ref('')
const previewLoading = ref(false)
const previewError = ref('')
const previewText = ref('')
const previewFile = ref<AgentArtifactDownload | null>(null)
const previewSheets = ref<Array<{ name: string; rows: string[][] }>>([])
const activeSheet = ref(0)
const activeRows = computed(() => previewSheets.value[activeSheet.value]?.rows || [])
let downloadEpoch = 0

function artifactIdentity(file: AgentArtifactDownload): string {
  return `${file.run_id}:${file.artifact_id}`
}

function retire(): void {
  downloadEpoch++
  busyId.value = ''
  downloadId.value = ''
  downloadError.value = ''
  downloadMessage.value = ''
  previewId.value = ''
  previewVisible.value = false
  previewLoading.value = false
  previewError.value = ''
  previewText.value = ''
  previewSheets.value = []
  activeSheet.value = 0
}

const scopeKey = () => JSON.stringify([props.scope, props.files.map(file => [file.run_id, file.artifact_id, file.uri, file.metadata]),
  getAuthSessionEpoch(), productReadScopeKey(readActiveModIdFromStorage())])
watch(scopeKey, retire, { flush: 'sync' })
onBeforeUnmount(retire)

function externalArtifactUrl(uri: string): string | null {
  try {
    const url = new URL(uri, window.location.href)
    return /^https?:$/.test(url.protocol) && url.origin !== window.location.origin ? url.href : null
  } catch {
    return null
  }
}

async function fetchBlob(file: AgentArtifactDownload): Promise<Blob> {
  const canonical = `/api/agent/runs/${file.run_id}/artifacts/${file.artifact_id}`
  const response = await agentRunsApi.downloadArtifactUrl(file.uri)
  if (!response.ok) throw new Error('artifact request failed')
  if (file.uri !== canonical) return response.blob()
  return verifiedArtifactDownload(response, file)
}

type SaveFileHandle = {
  name: string
  createWritable: () => Promise<{
    write: (data: Blob) => Promise<void>
    close: () => Promise<void>
    abort?: () => Promise<void>
  }>
}

function saveFilePicker(): ((options: { suggestedName?: string }) => Promise<SaveFileHandle>) | null {
  const picker = (window as unknown as {
    showSaveFilePicker?: (options: { suggestedName?: string }) => Promise<SaveFileHandle>
  }).showSaveFilePicker
  return typeof picker === 'function' ? picker.bind(window) : null
}

async function download(file: AgentArtifactDownload): Promise<void> {
  if (busyId.value || !props.files.includes(file)) return
  const requestedScope = scopeKey()
  const epoch = ++downloadEpoch
  const isCurrent = () => epoch === downloadEpoch && requestedScope === scopeKey()
  busyId.value = artifactIdentity(file)
  downloadId.value = artifactIdentity(file)
  downloadError.value = ''
  downloadMessage.value = ''
  try {
    const externalUrl = externalArtifactUrl(file.uri)
    if (externalUrl) {
      window.open(externalUrl, '_blank', 'noopener,noreferrer')
      if (isCurrent()) {
        downloadMessage.value = `已请求浏览器打开 ${file.name}，请查看浏览器下载记录。`
      }
      return
    }
    // Ask for the destination first: the native save dialog needs this click's
    // user activation, which a slow network request can consume.
    let handle: SaveFileHandle | null = null
    const picker = saveFilePicker()
    if (picker) {
      try {
        handle = await picker({ suggestedName: file.name })
      } catch (error) {
        if ((error as DOMException)?.name === 'AbortError') return
        handle = null
      }
    }
    const blob = await fetchBlob(file)
    if (!isCurrent()) return
    if (handle) {
      const writable = await handle.createWritable()
      try {
        await writable.write(blob)
        await writable.close()
      } catch (error) {
        await writable.abort?.().catch(() => undefined)
        throw error
      }
      downloadMessage.value = `已保存到「${handle.name}」。`
    } else {
      downloadBlob(blob, file.name)
      downloadMessage.value = `已发起下载，请查看浏览器下载记录。`
    }
  } catch (error) {
    if (isCurrent()) downloadError.value = error instanceof ArtifactDownloadIntegrityError ? error.message : '下载失败，请重试。'
  } finally {
    if (epoch === downloadEpoch) {
      busyId.value = ''
      downloadId.value = ''
    }
  }
}

function fileExtension(name: string): string {
  const index = name.lastIndexOf('.')
  return index >= 0 ? name.slice(index + 1).toLowerCase() : ''
}

async function preview(file: AgentArtifactDownload): Promise<void> {
  if (busyId.value || !props.files.includes(file)) return
  const requestedScope = scopeKey()
  const epoch = ++downloadEpoch
  const isCurrent = () => epoch === downloadEpoch && requestedScope === scopeKey()
  busyId.value = artifactIdentity(file)
  previewId.value = artifactIdentity(file)
  downloadError.value = ''
  downloadMessage.value = ''
  const externalUrl = externalArtifactUrl(file.uri)
  if (externalUrl) {
    try {
      window.open(externalUrl, '_blank', 'noopener,noreferrer')
      if (isCurrent()) downloadMessage.value = `已请求浏览器打开 ${file.name}。`
    } catch {
      if (isCurrent()) downloadError.value = '无法打开外部文件地址，请重试。'
    } finally {
      if (epoch === downloadEpoch) {
        busyId.value = ''
        previewId.value = ''
      }
    }
    return
  }
  previewFile.value = file
  previewName.value = file.name
  previewVisible.value = true
  previewLoading.value = true
  previewError.value = ''
  previewText.value = ''
  previewSheets.value = []
  activeSheet.value = 0
  try {
    const blob = await fetchBlob(file)
    if (!isCurrent()) return
    const extension = fileExtension(file.name)
    if (['xlsx', 'xls', 'csv'].includes(extension)) {
      const XLSX = await import('xlsx')
      const book = XLSX.read(await blob.arrayBuffer(), { type: 'array' })
      previewSheets.value = book.SheetNames.map((name) => ({
        name,
        rows: (XLSX.utils.sheet_to_json(book.Sheets[name], { header: 1, raw: false, defval: '' }) as unknown[][])
          .slice(0, 200)
          .map(row => row.slice(0, 30).map(cell => String(cell ?? ''))),
      }))
    } else if (['pdf', 'png', 'jpg', 'jpeg', 'gif', 'webp'].includes(extension)) {
      const url = URL.createObjectURL(blob)
      window.open(url, '_blank', 'noopener')
      setTimeout(() => URL.revokeObjectURL(url), 60_000)
      previewVisible.value = false
    } else if (['txt', 'md', 'json', 'log'].includes(extension)) {
      previewText.value = (await blob.text()).slice(0, 20_000)
    } else {
      previewError.value = '该文件暂不支持在线预览，请下载后查看。'
    }
  } catch (error) {
    if (isCurrent()) previewError.value = error instanceof ArtifactDownloadIntegrityError ? error.message : '预览失败，请下载后查看。'
  } finally {
    if (epoch === downloadEpoch) {
      busyId.value = ''
      previewId.value = ''
      previewLoading.value = false
    }
  }
}

function closePreview(): void {
  previewVisible.value = false
  previewSheets.value = []
  previewText.value = ''
  previewError.value = ''
}
</script>

<style scoped>
.agent-artifact-downloads {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.agent-artifact-file {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  border: 1px solid #e2e8f0;
  border-radius: 6px;
  background: #fff;
}
.agent-download-result {
  margin: 0;
  font-size: 11px;
  color: #15803d;
}
.agent-artifact-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  color: #334155;
}
.agent-preview-mask {
  position: fixed;
  inset: 0;
  z-index: 3000;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: rgb(15 23 42 / 45%);
}
.agent-preview-dialog {
  display: flex;
  flex-direction: column;
  width: min(1000px, 100%);
  max-height: 100%;
  border-radius: 10px;
  background: #fff;
  box-shadow: 0 18px 48px rgb(15 23 42 / 28%);
}
.agent-preview-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 14px;
  border-bottom: 1px solid #e2e8f0;
  font-size: 13px;
  color: #1e293b;
}
.agent-preview-close {
  border: 0;
  background: transparent;
  font-size: 18px;
  line-height: 1;
  cursor: pointer;
  color: #64748b;
}
.agent-preview-tabs {
  display: flex;
  gap: 6px;
  padding: 8px 14px 0;
  flex-wrap: wrap;
}
.agent-preview-tabs button {
  border: 1px solid #e2e8f0;
  border-radius: 6px;
  background: #f8fafc;
  padding: 3px 10px;
  font-size: 12px;
  cursor: pointer;
  color: #475569;
}
.agent-preview-tabs button.active {
  border-color: #2563eb;
  background: #eff6ff;
  color: #1d4ed8;
}
.agent-preview-scroll {
  margin: 10px 14px;
  overflow: auto;
  border: 1px solid #e2e8f0;
}
.agent-preview-scroll table {
  border-collapse: collapse;
  font-size: 12px;
  color: #334155;
}
.agent-preview-scroll td {
  min-width: 80px;
  max-width: 320px;
  padding: 4px 8px;
  border: 1px solid #e2e8f0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.agent-preview-text {
  max-height: 60vh;
  margin: 10px 14px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 12px;
  color: #334155;
}
.agent-preview-note {
  padding: 24px 14px;
  font-size: 12px;
  color: #64748b;
}
.agent-preview-foot {
  display: flex;
  justify-content: flex-end;
  padding: 10px 14px;
  border-top: 1px solid #e2e8f0;
}
</style>
