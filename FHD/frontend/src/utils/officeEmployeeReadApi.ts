import { primeCsrfCookie } from '@/api/core'
import {
  CSV_FULL_READ_EMPLOYEE_ID,
  EXCEL_FULL_READ_EMPLOYEE_ID,
  PDF_FULL_READ_EMPLOYEE_ID,
  PPT_FULL_READ_EMPLOYEE_ID,
  WORD_FULL_READ_EMPLOYEE_ID,
} from '@/constants/officeEmployeePack'
import type { ExcelAnalysisResult, ExcelFieldInfo, ExcelSheetDetail } from '@/types/excel'
import type { JsonValue } from '@/types/json'
import { apiFetch } from '@/utils/apiBase'
import { resolveOfficeInstalledPackIds } from '@/utils/officeToolDeskRows'
import { fetchEmployeePlannerStatus } from '@/utils/platformShellApi'
import { asArray, asRecord, asString } from '@/utils/typeGuards'
import { isDocumentIntakeAllowed } from '@/utils/documentIntake'
import { adminEmployeeMessage, executeAdminEmployee } from '@/utils/adminEmployeeRequest'

const CHAT_OFFICE_UPLOAD = '/api/platform-shell/chat-office-file-upload'
const TUTORIAL_OFFICE_UPLOAD = '/api/platform-shell/office-sample-upload'
const WORKSPACE_ROOT_PATH = '/api/platform-shell/workspace-root'
const WORKSPACE_READ_FILES = '/api/platform-shell/workspace-read-files'
const EXTRACT_GRID_UPLOAD_PATH = '/api/templates/extract-grid'

const EMPLOYEE_BY_EXTENSION: Record<string, string> = {
  '.xlsx': EXCEL_FULL_READ_EMPLOYEE_ID,
  '.xlsm': EXCEL_FULL_READ_EMPLOYEE_ID,
  '.xls': EXCEL_FULL_READ_EMPLOYEE_ID,
  '.csv': CSV_FULL_READ_EMPLOYEE_ID,
  '.docx': WORD_FULL_READ_EMPLOYEE_ID,
  '.doc': WORD_FULL_READ_EMPLOYEE_ID,
  '.pdf': PDF_FULL_READ_EMPLOYEE_ID,
  '.pptx': PPT_FULL_READ_EMPLOYEE_ID,
  '.ppt': PPT_FULL_READ_EMPLOYEE_ID,
}

let cachedWorkspaceRoot = ''

async function resolveWorkspaceRoot(fromUpload?: string): Promise<string> {
  const direct = asString(fromUpload).trim()
  if (direct) return direct
  if (cachedWorkspaceRoot) return cachedWorkspaceRoot
  await ensureCsrf()
  const res = await apiFetch(WORKSPACE_ROOT_PATH)
  const body = await res.json().catch(() => ({}))
  const root = asString(asRecord(body?.data).workspace_root).trim()
  if (root) cachedWorkspaceRoot = root
  return root
}

async function postOfficeFile(file: File, endpoint: string): Promise<Record<string, unknown>> {
  await ensureCsrf()
  const fd = new FormData()
  fd.append('file', file)
  const res = await apiFetch(endpoint, { method: 'POST', body: fd })
  const body = await res.json().catch(() => ({}))
  if (!res.ok || body?.success === false) {
    throw new Error(String(body?.message || body?.error || `上传失败 HTTP ${res.status}`))
  }
  return asRecord(body?.data || body)
}

async function uploadOfficeFile(file: File, endpoint: string): Promise<OfficeFileUploadResult> {
  const data = await postOfficeFile(file, endpoint)
  const file_path = asString(data.file_path).trim()
  const workspace_root = await resolveWorkspaceRoot(asString(data.workspace_root))
  if (!file_path || !workspace_root) {
    throw new Error('上传成功但未返回 file_path / workspace_root')
  }
  return {
    file_path,
    ...(asString(data.upload_id).trim() ? { upload_id: asString(data.upload_id).trim() } : {}),
    ...(asString(data.attachment_warning).trim() ? { attachment_warning: asString(data.attachment_warning).trim() } : {}),
    workspace_root,
    filename: asString(data.filename || file.name).trim() || file.name,
  }
}

export async function uploadChatDocumentAttachment(file: File, chatSessionId?: string): Promise<{ uploadId: string; name: string }> {
  const query = new URLSearchParams({ attachment_only: 'true' })
  if (chatSessionId) query.set('chat_session_id', chatSessionId)
  const data = await postOfficeFile(file, `${CHAT_OFFICE_UPLOAD}?${query}`)
  const uploadId = asString(data.upload_id).trim()
  if (!uploadId) throw new Error('上传未返回附件凭证')
  return { uploadId, name: asString(data.filename).trim() || file.name }
}

function isMissingPlatformShellUpload(err: unknown): boolean {
  const msg = String((err as Error)?.message || err || '')
  return /404|405|Not Found|Method Not Allowed/i.test(msg)
}

async function uploadViaExtractGrid(file: File): Promise<OfficeFileUploadResult> {
  await ensureCsrf()
  const fd = new FormData()
  fd.append('file', file)
  fd.append('analyze_all_sheets', 'false')
  const res = await apiFetch(EXTRACT_GRID_UPLOAD_PATH, { method: 'POST', body: fd })
  const body = await res.json().catch(() => ({}))
  if (!res.ok || body?.success === false) {
    throw new Error(String(body?.message || body?.detail || `上传失败 HTTP ${res.status}`))
  }
  const data = asRecord(body)
  const preview = asRecord(data.preview_data)
  const file_path = asString(data.file_path || preview.file_path).trim()
  const workspace_root = await resolveWorkspaceRoot(asString(data.workspace_root))
  if (!file_path || !workspace_root) {
    throw new Error('extract-grid 上传成功但未返回 file_path / workspace_root')
  }
  return {
    file_path,
    ...(asString(data.upload_id).trim() ? { upload_id: asString(data.upload_id).trim() } : {}),
    ...(asString(data.attachment_warning).trim() ? { attachment_warning: asString(data.attachment_warning).trim() } : {}),
    workspace_root,
    filename: asString(data.template_name || file.name).trim() || file.name,
  }
}

export async function uploadChatOfficeFile(file: File): Promise<OfficeFileUploadResult> {
  try {
    return await uploadOfficeFile(file, CHAT_OFFICE_UPLOAD)
  } catch (e) {
    if (!isMissingPlatformShellUpload(e)) throw e
    try {
      return await uploadOfficeFile(file, TUTORIAL_OFFICE_UPLOAD)
    } catch (e2) {
      if (!isMissingPlatformShellUpload(e2)) throw e2
      return uploadViaExtractGrid(file)
    }
  }
}

const EMPLOYEE_LEGACY_RUN_PATHS: Record<string, string> = {
  [EXCEL_FULL_READ_EMPLOYEE_ID]: `/api/mod/${EXCEL_FULL_READ_EMPLOYEE_ID}/employees/${EXCEL_FULL_READ_EMPLOYEE_ID}/run`,
  [CSV_FULL_READ_EMPLOYEE_ID]: `/api/mod/${CSV_FULL_READ_EMPLOYEE_ID}/employees/${CSV_FULL_READ_EMPLOYEE_ID}/run`,
  [PDF_FULL_READ_EMPLOYEE_ID]: `/api/mod/${PDF_FULL_READ_EMPLOYEE_ID}/employees/${PDF_FULL_READ_EMPLOYEE_ID}/run`,
  [PPT_FULL_READ_EMPLOYEE_ID]: `/api/mod/${PPT_FULL_READ_EMPLOYEE_ID}/employees/${PPT_FULL_READ_EMPLOYEE_ID}/run`,
  [WORD_FULL_READ_EMPLOYEE_ID]: `/api/mod/${WORD_FULL_READ_EMPLOYEE_ID}/employees/${WORD_FULL_READ_EMPLOYEE_ID}/run`,
}

function unwrapLocalEmployeeData(body: Record<string, unknown>): Record<string, unknown> {
  const outerData = asRecord(body.data)
  const runtimeResult = asRecord(outerData.result)
  const outputs = asArray<Record<string, unknown>>(runtimeResult.outputs)
  for (const row of outputs) {
    const output = asRecord(row.output)
    if (Object.keys(output).length) return output
  }
  if (Object.keys(runtimeResult).length) return runtimeResult
  if (Object.keys(outerData).length) return outerData
  return body
}

export type OfficeEmployeeOutputFile = {
  path: string
  kind: 'json' | 'text' | 'binary'
  json?: Record<string, unknown>
  text?: string
}

export function isOfficeDockingFileSupported(fileName: string): boolean {
  return isDocumentIntakeAllowed(fileName, 'office')
}

export function resolveOfficeReadEmployeeForFile(fileName: string): string {
  const ext = fileName.includes('.') ? `.${fileName.split('.').pop()?.toLowerCase()}` : ''
  return EMPLOYEE_BY_EXTENSION[ext] || ''
}

export async function readOfficeEmployeeOutputs(workspaceRoot: string, paths: string[]): Promise<OfficeEmployeeOutputFile[]> {
  const relPaths = paths.map((p) => asString(p).trim()).filter(Boolean)
  if (!relPaths.length) return []
  await ensureCsrf()
  const res = await apiFetch(WORKSPACE_READ_FILES, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace_root: workspaceRoot, file_paths: relPaths }),
  })
  const body = await res.json().catch(() => ({}))
  if (!res.ok || body?.success === false) {
    throw new Error(String(body?.message || body?.error || `读取输出文件失败 HTTP ${res.status}`))
  }
  return asArray<Record<string, unknown>>(body?.data?.files).map((row) => ({
    path: asString(row.path),
    kind: (asString(row.kind) as OfficeEmployeeOutputFile['kind']) || 'text',
    json: asRecord(row.json),
    text: asString(row.text),
  }))
}

export type OfficeFileUploadResult = {
  upload_id?: string
  attachment_warning?: string
  file_path: string
  workspace_root: string
  filename: string
}

async function ensureCsrf(): Promise<void> {
  const { readCsrfTokenFromCookie } = await import('@/utils/csrfCookie')
  if (readCsrfTokenFromCookie()) return
  await primeCsrfCookie()
}

export async function uploadTutorialOfficeFile(file: File): Promise<OfficeFileUploadResult> {
  return uploadOfficeFile(file, TUTORIAL_OFFICE_UPLOAD)
}

export async function isOfficeExcelReadInstalled(force = false): Promise<boolean> {
  try {
    const st = await fetchEmployeePlannerStatus(force)
    return resolveOfficeInstalledPackIds(st).includes(EXCEL_FULL_READ_EMPLOYEE_ID)
  } catch {
    return false
  }
}

export async function runOfficeEmployeeRead(
  employeeId: string,
  filePath: string,
  workspaceRoot: string,
  options?: { outputRelpath?: string },
): Promise<Record<string, unknown>> {
  const legacyPath = EMPLOYEE_LEGACY_RUN_PATHS[employeeId]
  if (!legacyPath) throw new Error(`未知办公员工：${employeeId}`)
  await ensureCsrf()
  const payload: Record<string, unknown> = {
    file_path: filePath,
    workspace_root: workspaceRoot,
    action: 'convert',
  }
  if (options?.outputRelpath) payload.output_relpath = options.outputRelpath
  const request = async (path: string, init: RequestInit) => {
    const response = await apiFetch(path, init)
    const receipt = asRecord(await response.json().catch(() => ({})))
    if (!response.ok) throw Object.assign(new Error(String(receipt.message || receipt.error || `员工回执读取失败 HTTP ${response.status}`)), { status: response.status })
    return receipt
  }
  const body = await executeAdminEmployee(employeeId, {
      task: 'convert',
      input_data: payload,
      workspace_root: workspaceRoot,
      retry_max: 1,
  }, {
    post: (path, data) => request(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }),
    get: (path) => request(path, { method: 'GET' }),
  })
  if (body.success !== true) throw new Error(adminEmployeeMessage(body))
  return unwrapLocalEmployeeData(body)
}

function workbookPayloadFromEmployeeData(data: Record<string, unknown>): Record<string, unknown> {
  const items = asArray<unknown>(data.items)
  for (const item of items) {
    const row = asRecord(item)
    if (asArray(row.sheets).length) return row
  }
  if (asArray(data.sheets).length) return data
  const summary = asString(data.summary).trim()
  if (summary.startsWith('{')) {
    try {
      return asRecord(JSON.parse(summary))
    } catch {
      /* ignore */
    }
  }
  return data
}

function toExcelCellValue(value: unknown): JsonValue {
  if (value === null || typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
    return value
  }
  if (Array.isArray(value)) {
    return value.map((item) => toExcelCellValue(item))
  }
  if (value && typeof value === 'object') {
    const out: Record<string, JsonValue> = {}
    for (const [key, nested] of Object.entries(value as Record<string, unknown>)) {
      out[key] = toExcelCellValue(nested)
    }
    return out
  }
  return value == null ? null : String(value)
}

export function mapOfficeExcelReadToAnalysisResult(
  upload: OfficeFileUploadResult,
  employeeData: Record<string, unknown>,
): ExcelAnalysisResult {
  const book = workbookPayloadFromEmployeeData(employeeData)
  const rawSheets = asArray<Record<string, unknown>>(book.sheets)
  const sheetDetails: ExcelSheetDetail[] = rawSheets.map((sheet, idx) => {
    const headers = asArray<Record<string, unknown>>(sheet.headers)
    const fields: ExcelFieldInfo[] = headers
      .map((h) => asString(h.display || h.value).trim())
      .filter(Boolean)
      .map((name) => ({ name, label: name, type: 'dynamic' }))
    const sample_rows = asArray<Record<string, unknown>>(sheet.rows).map((row) => {
      const cells = asRecord(row.cells)
      const source = Object.keys(cells).length ? cells : row
      return Object.fromEntries(Object.entries(source).map(([key, value]) => [key, toExcelCellValue(value)]))
    })
    const gridRows = [
      fields.map((f) => f.label || f.name || ''),
      ...sample_rows.slice(0, 20).map((row) =>
        fields.map((f) => {
          const key = String(f.name || f.label || '')
          const val = row[key]
          return val == null ? '' : String(val)
        }),
      ),
    ]
    return {
      sheet_index: idx + 1,
      sheet_name: asString(sheet.name || `Sheet${idx + 1}`),
      fields,
      sample_rows,
      grid_preview: { rows: gridRows },
      tables: [],
    }
  })
  const first = sheetDetails[0]
  return {
    fields: first?.fields?.map((field) => String(field.label || field.name || '')).filter(Boolean),
    sheets: sheetDetails,
    preview_data: {
      sheet_name: first?.sheet_name,
      sheet_names: sheetDetails.map((s) => String(s.sheet_name || '')),
      file_path: upload.file_path,
      sample_rows: first?.sample_rows,
      grid_preview: first?.grid_preview,
      all_sheets: sheetDetails,
    },
  }
}

export function summarizeOfficeExcelRead(fileName: string, employeeData: Record<string, unknown>): string {
  const book = workbookPayloadFromEmployeeData(employeeData)
  const sheets = asArray<Record<string, unknown>>(book.sheets)
  const lines = sheets.slice(0, 12).map((sheet, idx) => {
    const name = asString(sheet.name || `Sheet${idx + 1}`)
    const rowCount = asArray(sheet.rows).length
    const fieldCount = asArray(sheet.headers).length
    return `Sheet ${idx + 1}（${name}）：词条${fieldCount}，数据行${rowCount}`
  })
  return [
    'Excel 读取完成（办公包 · Excel 读取员）',
    `文件：${fileName}`,
    `工作表总数：${Math.max(sheets.length, 1)}`,
    ...(lines.length ? ['分表摘要：', ...lines] : []),
    asString(employeeData.summary).trim() ? `员工摘要：${asString(employeeData.summary).slice(0, 400)}` : '',
  ]
    .filter(Boolean)
    .join('\n')
}

export async function readExcelViaOfficePack(file: File): Promise<{
  upload: OfficeFileUploadResult
  employeeData: Record<string, unknown>
  result: ExcelAnalysisResult
  summary: string
}> {
  const upload = await uploadChatOfficeFile(file)
  const employeeData = await runOfficeEmployeeRead(EXCEL_FULL_READ_EMPLOYEE_ID, upload.file_path, upload.workspace_root)
  if (employeeData.ok === false) {
    throw new Error(asString(employeeData.error || employeeData.summary) || 'Excel 读取员执行失败')
  }
  const result = mapOfficeExcelReadToAnalysisResult(upload, employeeData)
  const summary = summarizeOfficeExcelRead(file.name, employeeData)
  return { upload, employeeData, result, summary }
}

export async function readWordViaOfficePack(file: File, uploaded?: OfficeFileUploadResult): Promise<{ ok: boolean; summary: string }> {
  const upload = uploaded || (await uploadTutorialOfficeFile(file))
  const workspaceRoot = upload.workspace_root
  if (!workspaceRoot) {
    throw new Error('办公样本上传未返回 workspace_root')
  }
  const employeeData = await runOfficeEmployeeRead(WORD_FULL_READ_EMPLOYEE_ID, upload.file_path, workspaceRoot)
  const ok = employeeData.ok !== false
  const summary = asString(employeeData.summary || employeeData.error).trim()
  return { ok, summary: summary || (ok ? 'Word 读取完成' : 'Word 读取失败') }
}
