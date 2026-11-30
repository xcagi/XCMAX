from pathlib import Path


def replace_once(path: str, old: str, new: str) -> None:
    file_path = Path(path)
    text = file_path.read_text(encoding="utf-8")
    if text.count(old) != 1:
        raise SystemExit(f"anchor drifted in {path}: expected one match, got {text.count(old)}")
    file_path.write_text(text.replace(old, new, 1), encoding="utf-8")


replace_once(
    "FHD/app/fastapi_routes/domains/agent/task_routes.py",
    '''def _with_related_artifacts(
    orchestrator: AgentOrchestrator, run: Any, payload: dict[str, Any]
) -> dict[str, Any]:
    """Expose business outputs produced by a Xiaox run's child tool runs."""
    if payload.get("artifacts"):
        return payload
    calls = (getattr(run, "metadata", {}) or {}).get("xiaox_runtime") or {}
    calls = calls.get("calls") if isinstance(calls, dict) else {}
    if not isinstance(calls, dict):
        return payload
    artifacts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for call in calls.values():
        child_id = str(call.get("child_run_id") or "") if isinstance(call, dict) else ""
        if not child_id:
            continue
        child = orchestrator.get_run(child_id)
        if (
            child is None
            or child.user_id != run.user_id
            or tenant_id_of_run(child) != tenant_id_of_run(run)
        ):
            continue
        for artifact in public_run_dict(child).get("artifacts") or []:
            key = (str(artifact.get("artifact_id") or ""), str(artifact.get("uri") or ""))
            if key in seen:
                continue
            seen.add(key)
            artifacts.append(artifact)
    if artifacts:
        payload["artifacts"] = artifacts
    return payload
''',
    '''def _with_related_artifacts(
    orchestrator: AgentOrchestrator, run: Any, payload: dict[str, Any]
) -> dict[str, Any]:
    """Merge parent and authorized child outputs with authoritative producer identity."""
    artifacts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def append_from(producer_run_id: str, values: Any) -> None:
        if not isinstance(values, list):
            return
        for raw in values:
            if not isinstance(raw, dict):
                continue
            artifact = dict(raw)
            artifact["run_id"] = producer_run_id
            artifact_id = str(artifact.get("artifact_id") or "")
            uri = str(artifact.get("uri") or "")
            identity = artifact_id or uri
            if not identity:
                continue
            key = (producer_run_id, identity)
            if key in seen:
                continue
            seen.add(key)
            artifacts.append(artifact)

    append_from(str(run.run_id), payload.get("artifacts"))
    calls = (getattr(run, "metadata", {}) or {}).get("xiaox_runtime") or {}
    calls = calls.get("calls") if isinstance(calls, dict) else {}
    if isinstance(calls, dict):
        for call in calls.values():
            child_id = str(call.get("child_run_id") or "") if isinstance(call, dict) else ""
            if not child_id:
                continue
            child = orchestrator.get_run(child_id)
            if (
                child is None
                or child.user_id != run.user_id
                or tenant_id_of_run(child) != tenant_id_of_run(run)
            ):
                continue
            append_from(str(child.run_id), public_run_dict(child).get("artifacts"))
    if artifacts:
        payload["artifacts"] = artifacts
    return payload
''',
)

replace_once(
    "FHD/tests/test_routes/test_agent_task_scope_queries.py",
    "from app.application.agent_orchestrator.run_models import AgentRun\n",
    "from app.application.agent_orchestrator.run_models import AgentArtifact, AgentRun\n",
)

backend_test_anchor = '''def _principal(mod_id: str = "") -> Any:
    return SimpleNamespace(user_id="u1", tenant_id="t1", mod_authorization={"mod_id": mod_id})


'''
backend_tests = '''def _principal(mod_id: str = "") -> Any:
    return SimpleNamespace(user_id="u1", tenant_id="t1", mod_authorization={"mod_id": mod_id})


def _artifact_run(
    run_id: str,
    *,
    user_id: str = "u1",
    tenant_id: str = "t1",
    artifacts: list[AgentArtifact] | None = None,
    child_run_ids: list[str] | None = None,
) -> AgentRun:
    metadata: dict[str, Any] = {"runtime_context": {"tenant_id": tenant_id}}
    if child_run_ids is not None:
        metadata["xiaox_runtime"] = {
            "calls": {
                f"call-{index}": {"child_run_id": child_id}
                for index, child_id in enumerate(child_run_ids)
            }
        }
    return AgentRun(
        run_id=run_id,
        user_id=user_id,
        message=run_id,
        artifacts=list(artifacts or []),
        metadata=metadata,
    )


def _artifact(artifact_id: str, uri: str) -> AgentArtifact:
    return AgentArtifact(
        artifact_id=artifact_id,
        artifact_type="file",
        name=f"{artifact_id}.txt",
        uri=uri,
    )


def test_related_artifacts_merge_parent_and_child_with_authoritative_run_ids() -> None:
    parent = _artifact_run(
        "parent-run",
        artifacts=[_artifact("shared", "/parent/shared")],
        child_run_ids=["child-run"],
    )
    child = _artifact_run(
        "child-run",
        artifacts=[
            _artifact("shared", "/child/shared"),
            _artifact("child-only", "/child/only"),
        ],
    )
    payload = parent.to_dict()

    projected = task_routes._with_related_artifacts(_Orchestrator([parent, child]), parent, payload)

    assert [
        (artifact["run_id"], artifact["artifact_id"])
        for artifact in projected["artifacts"]
    ] == [
        ("parent-run", "shared"),
        ("child-run", "shared"),
        ("child-run", "child-only"),
    ]


def test_related_artifacts_deduplicate_only_within_the_same_producer() -> None:
    parent = _artifact_run(
        "parent-run",
        artifacts=[_artifact("same-id", "/parent")],
        child_run_ids=["child-run", "child-run"],
    )
    child = _artifact_run(
        "child-run",
        artifacts=[
            _artifact("same-id", "/child/first"),
            _artifact("same-id", "/child/second"),
        ],
    )

    projected = task_routes._with_related_artifacts(
        _Orchestrator([parent, child]), parent, parent.to_dict()
    )

    assert [
        (artifact["run_id"], artifact["artifact_id"], artifact["uri"])
        for artifact in projected["artifacts"]
    ] == [
        ("parent-run", "same-id", "/parent"),
        ("child-run", "same-id", "/child/first"),
    ]


def test_related_artifacts_exclude_cross_scope_children_and_keep_parent() -> None:
    parent = _artifact_run(
        "parent-run",
        artifacts=[_artifact("parent", "/parent")],
        child_run_ids=["other-user", "other-tenant"],
    )
    other_user = _artifact_run(
        "other-user", user_id="u2", artifacts=[_artifact("private-user", "/private-user")]
    )
    other_tenant = _artifact_run(
        "other-tenant",
        tenant_id="t2",
        artifacts=[_artifact("private-tenant", "/private-tenant")],
    )

    projected = task_routes._with_related_artifacts(
        _Orchestrator([parent, other_user, other_tenant]), parent, parent.to_dict()
    )

    assert projected["artifacts"] == [
        {
            **parent.artifacts[0].to_dict(),
            "run_id": "parent-run",
        }
    ]


def test_non_xiaox_parent_artifact_keeps_projection_and_run_identity() -> None:
    parent = _artifact_run("plain-run", artifacts=[_artifact("plain", "/plain")])

    projected = task_routes._with_related_artifacts(_Orchestrator([parent]), parent, parent.to_dict())

    assert projected["artifacts"][0]["run_id"] == "plain-run"
    assert projected["artifacts"][0]["artifact_id"] == "plain"


'''
replace_once(
    "FHD/tests/test_routes/test_agent_task_scope_queries.py",
    backend_test_anchor,
    backend_tests,
)

replace_once(
    "FHD/frontend/src/api/agentRuns.ts",
    '''export interface AgentArtifact {
  artifact_id: string
''',
    '''export interface AgentArtifact {
  artifact_id: string
  run_id?: string
''',
)

component_path = "FHD/frontend/src/components/chat/AgentArtifactDownloadList.vue"
replace_once(
    component_path,
    '''const scopeKey = () => JSON.stringify([props.scope, props.files.map(file => [file.uri, file.metadata]),
  getAuthSessionEpoch(), productReadScopeKey(readActiveModIdFromStorage())])
watch(scopeKey, retire, { flush: 'sync' })
onBeforeUnmount(retire)

async function fetchBlob(file: AgentArtifactDownload): Promise<Blob> {
''',
    '''const scopeKey = () => JSON.stringify([props.scope, props.files.map(file => [file.uri, file.metadata]),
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
''',
)
replace_once(
    component_path,
    '''  try {
    // Ask for the destination first: the native save dialog needs this click's
    // user activation, which a slow network request can consume.
    let handle: SaveFileHandle | null = null
''',
    '''  try {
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
''',
)
replace_once(
    component_path,
    '''      downloadBlob(blob, file.name)
      downloadMessage.value = `已下载 ${file.name}，保存在系统「下载」目录。`
''',
    '''      downloadBlob(blob, file.name)
      downloadMessage.value = `已发起下载，请查看浏览器下载记录。`
''',
)
replace_once(
    component_path,
    '''  busyId.value = file.uri
  previewId.value = file.uri
  previewFile.value = file
  previewName.value = file.name
  previewVisible.value = true
''',
    '''  busyId.value = file.uri
  previewId.value = file.uri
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
''',
)

frontend_test_path = "FHD/frontend/src/components/chat/AgentArtifactDownloadList.test.ts"
replace_once(
    frontend_test_path,
    '''    expect(wrapper.get('.agent-download-result').text()).toContain('已下载')
''',
    '''    expect(wrapper.get('.agent-download-result').text()).toContain('已发起下载')
    expect(wrapper.get('.agent-download-result').text()).not.toContain('系统「下载」目录')
''',
)
frontend_anchor = '''  it('uses a tool-provided custom download address', async () => {
    const custom = { ...file, uri: '/api/shipment/documents/42/download' }
    const request = vi.spyOn(agentRunsApi, 'downloadArtifactUrl').mockResolvedValue(new Response(content))
    const save = vi.spyOn(downloads, 'downloadBlob').mockImplementation(() => {})
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [custom], scope: 'turn-1' } })
    await wrapper.get('.agent-artifact-download').trigger('click')
    await vi.waitFor(() => expect(save).toHaveBeenCalledOnce())
    expect(request).toHaveBeenCalledExactlyOnceWith(custom.uri)
  })

'''
frontend_tests = frontend_anchor + '''  it('keeps an absolute same-origin custom address on the authenticated path', async () => {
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

'''
replace_once(frontend_test_path, frontend_anchor, frontend_tests)

changelog = Path("FHD/CHANGELOG.md")
text = changelog.read_text(encoding="utf-8")
marker = "## Unreleased\n"
bullet = (
    "- 修复任务面板父子产物合并、生产运行身份去重、外域文件下载鉴权泄漏风险，"
    "并将浏览器回退文案改为可核验的“已发起下载”。\n"
)
if bullet not in text:
    if marker not in text:
        raise SystemExit("Unreleased changelog anchor missing")
    changelog.write_text(text.replace(marker, marker + bullet, 1), encoding="utf-8")
