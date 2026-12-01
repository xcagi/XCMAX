import { createHash } from 'node:crypto'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import agentRunsApi from '@/api/agentRuns'
import * as downloads from '@/utils'
import { readAgentArtifactDownloads } from '@/utils/agentArtifactDownloads'
import { updateProductReadAccountScope } from '@/utils/productReadAccountScope'
import AgentArtifactDownloadList from './AgentArtifactDownloadList.vue'

enableAutoUnmount(afterEach)
const content = 'verified result'
const checksum = (bytes: string) => createHash('sha256').update(bytes).digest('hex')
const file = {
  run_id: 'run-child', artifact_id: 'xlsx_verified', artifact_type: 'file' as const,
  name: 'result.txt', uri: '/api/agent/runs/run-child/artifacts/xlsx_verified',
  metadata: { sha256: checksum(content), size_bytes: content.length },
}
function response(bytes = content): Response {
  return new Response(bytes, { headers: {
    'Content-Type': 'application/octet-stream',
    'X-Artifact-SHA256': checksum(bytes), 'X-Artifact-Size': String(bytes.length),
  } })
}

describe('verified artifact delivery', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    delete (window as unknown as { showSaveFilePicker?: unknown }).showSaveFilePicker
  })

  it('lets the user choose a custom save location', async () => {
    const chunks: Blob[] = []
    const picker = vi.fn().mockResolvedValue({
      name: '我的报表.xlsx',
      createWritable: async () => ({
        write: async (blob: Blob) => { chunks.push(blob) },
        close: async () => undefined,
      }),
    })
    Object.assign(window, { showSaveFilePicker: picker })
    const save = vi.spyOn(downloads, 'downloadBlob').mockImplementation(() => {})
    vi.spyOn(agentRunsApi, 'downloadArtifactUrl').mockResolvedValue(response())
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [file], scope: 'turn-1' } })
    await wrapper.get('.agent-artifact-download').trigger('click')
    await vi.waitFor(() => expect(chunks).toHaveLength(1))
    expect(picker).toHaveBeenCalledWith({ suggestedName: file.name })
    expect(save).not.toHaveBeenCalled()
    expect(wrapper.get('.agent-download-result').text()).toContain('已保存到「我的报表.xlsx」')
  })

  it('does not fetch when the user cancels the save dialog', async () => {
    Object.assign(window, {
      showSaveFilePicker: vi.fn().mockRejectedValue(new DOMException('canceled', 'AbortError')),
    })
    const request = vi.spyOn(agentRunsApi, 'downloadArtifactUrl')
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [file], scope: 'turn-1' } })
    await wrapper.get('.agent-artifact-download').trigger('click')
    await flushPromises()
    expect(request).not.toHaveBeenCalled()
    expect(wrapper.get('.agent-artifact-download').text()).toBe('下载')
  })

  it('retains the custom download address and verified checksum through the file projection', () => {
    expect(readAgentArtifactDownloads([file])).toEqual([file])
    expect(readAgentArtifactDownloads([{ ...file, uri: '/api/shipment/documents/42/download' }])[0]?.uri)
      .toBe('/api/shipment/documents/42/download')
  })

  it('rejects unsafe addresses, run overrides and malformed integrity metadata', () => {
    expect(readAgentArtifactDownloads([{ ...file, uri: 'javascript:alert(1)' }])).toEqual([])
    expect(readAgentArtifactDownloads([{ ...file, run_id: 'different' }], 'run-child')).toEqual([])
    expect(readAgentArtifactDownloads([{ ...file, metadata: { sha256: 'invalid' } }])).toEqual([])
    expect(readAgentArtifactDownloads([{ ...file, metadata: { ...file.metadata, size_bytes: -1 } }])).toEqual([])
  })

  it('downloads through the artifact custom address with authenticated request headers', async () => {
    const request = vi.spyOn(agentRunsApi, 'downloadArtifactUrl').mockResolvedValue(response())
    const save = vi.spyOn(downloads, 'downloadBlob').mockImplementation(() => {})
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [file], scope: 'turn-1' } })
    await wrapper.get('.agent-artifact-download').trigger('click')
    await vi.waitFor(() => expect(save).toHaveBeenCalledOnce())
    expect(request).toHaveBeenCalledExactlyOnceWith(file.uri)
    expect(save.mock.calls[0]?.[1]).toBe(file.name)
    expect(wrapper.get('.agent-download-result').text()).toContain('已发起下载')
    expect(wrapper.get('.agent-download-result').text()).not.toContain('系统「下载」目录')
  })

  it('uses a tool-provided custom download address', async () => {
    const custom = { ...file, uri: '/api/shipment/documents/42/download' }
    const request = vi.spyOn(agentRunsApi, 'downloadArtifactUrl').mockResolvedValue(new Response(content))
    const save = vi.spyOn(downloads, 'downloadBlob').mockImplementation(() => {})
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [custom], scope: 'turn-1' } })
    await wrapper.get('.agent-artifact-download').trigger('click')
    await vi.waitFor(() => expect(save).toHaveBeenCalledOnce())
    expect(request).toHaveBeenCalledExactlyOnceWith(custom.uri)
  })

  it('keeps an absolute same-origin custom address on the authenticated path', async () => {
    const custom = {
      ...file,
      uri: new URL('/api/shipment/documents/42/download', window.location.href).href,
    }
    const request = vi.spyOn(agentRunsApi, 'downloadArtifactUrl').mockResolvedValue(new Response(content))
    const save = vi.spyOn(downloads, 'downloadBlob').mockImplementation(() => {})
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [custom], scope: 'turn-1' } })
    await wrapper.get('.agent-artifact-download').trigger('click')
    await vi.waitFor(() => expect(save).toHaveBeenCalledOnce())
    expect(request).toHaveBeenCalledExactlyOnceWith(custom.uri)
  })

  it('opens a cross-origin download without sending site credentials or showing a save picker', async () => {
    const external = { ...file, uri: 'https://files.example.test/result.txt' }
    const request = vi.spyOn(agentRunsApi, 'downloadArtifactUrl')
    const picker = vi.fn()
    Object.assign(window, { showSaveFilePicker: picker })
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [external], scope: 'turn-1' } })

    await wrapper.get('.agent-artifact-download').trigger('click')
    await flushPromises()

    expect(open).toHaveBeenCalledExactlyOnceWith(
      external.uri, '_blank', 'noopener,noreferrer',
    )
    expect(request).not.toHaveBeenCalled()
    expect(picker).not.toHaveBeenCalled()
    expect(wrapper.get('.agent-download-result').text()).toContain('已请求浏览器打开')
  })

  it('opens a cross-origin preview without fetching it through the authenticated client', async () => {
    const external = { ...file, uri: 'https://files.example.test/result.txt' }
    const request = vi.spyOn(agentRunsApi, 'downloadArtifactUrl')
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [external], scope: 'turn-1' } })

    await wrapper.findAll('button').find(button => button.text() === '预览')!.trigger('click')
    await flushPromises()

    expect(open).toHaveBeenCalledExactlyOnceWith(
      external.uri, '_blank', 'noopener,noreferrer',
    )
    expect(request).not.toHaveBeenCalled()
    expect(wrapper.find('.agent-preview-mask').exists()).toBe(false)
  })

  it('previews only bytes matching the original receipt', async () => {
    const request = vi.spyOn(agentRunsApi, 'downloadArtifactUrl').mockResolvedValue(response())
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [file], scope: 'turn-1' } })
    await wrapper.findAll('button').find(button => button.text() === '预览')!.trigger('click')
    await vi.waitFor(() => expect(wrapper.get('.agent-preview-text').text()).toBe(content))
    expect(request).toHaveBeenCalledExactlyOnceWith(file.uri)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it.each(['changed bytes', 'wrong size', 'wrong transport digest', 'missing digest'])('rejects %s before showing a preview', async failure => {
    const selected = failure === 'missing digest' ? { ...file, metadata: undefined }
      : failure === 'wrong size' ? { ...file, metadata: { ...file.metadata, size_bytes: 1 } } : file
    const reply = response(failure === 'changed bytes' ? 'changed result' : content)
    if (failure === 'wrong transport digest') reply.headers.set('X-Artifact-SHA256', 'invalid')
    if (failure === 'missing digest') reply.headers.delete('X-Artifact-SHA256')
    vi.spyOn(agentRunsApi, 'downloadArtifactUrl').mockResolvedValue(reply)
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [selected], scope: 'turn-1' } })
    await wrapper.findAll('button').find(button => button.text() === '预览')!.trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[role="alert"]').exists()).toBe(true))
    expect(wrapper.get('[role="alert"]').text()).toContain('文件未通过完整性核验')
  })

  it.each(['account', 'receipt', 'unmount'])('discards an in-flight preview after %s changes', async change => {
    let resolve!: (reply: Response) => void
    vi.spyOn(agentRunsApi, 'downloadArtifactUrl').mockReturnValue(new Promise(done => { resolve = done }))
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [file], scope: 'turn-1' } })
    await wrapper.findAll('button').find(button => button.text() === '预览')!.trigger('click')
    if (change === 'account') updateProductReadAccountScope({ localUserId: 'another-owner' })
    if (change === 'receipt') await wrapper.setProps({ files: [{ ...file, metadata: { ...file.metadata, sha256: checksum('changed') } }] })
    if (change === 'unmount') wrapper.unmount()
    resolve(response())
    await flushPromises()
    expect(wrapper.find('.agent-preview-text').exists()).toBe(false)
  })

  it('keeps same-address artifacts from different producers as independent rows', () => {
    const sharedUri = '/api/shared/results/report.txt'
    const projected = readAgentArtifactDownloads([
      { ...file, run_id: 'run-parent', artifact_id: 'parent-output', name: 'parent.txt', uri: sharedUri },
      { ...file, run_id: 'run-child', artifact_id: 'child-output', name: 'child.txt', uri: sharedUri },
    ])

    expect(projected).toHaveLength(2)
    expect(projected.map(item => [item.run_id, item.artifact_id])).toEqual([
      ['run-parent', 'parent-output'],
      ['run-child', 'child-output'],
    ])

    const wrapper = mount(AgentArtifactDownloadList, {
      props: { files: projected, scope: 'turn-shared-uri' },
    })
    expect(wrapper.findAll('.agent-artifact-file')).toHaveLength(2)
    expect(wrapper.findAll('.agent-artifact-name').map(node => node.text())).toEqual([
      'parent.txt',
      'child.txt',
    ])
  })

})
