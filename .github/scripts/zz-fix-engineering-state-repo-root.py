from pathlib import Path

implementation = Path("FHD/scripts/ci/para_pr_integration.py")
text = implementation.read_text(encoding="utf-8")
old_guard = 'def _api(endpoint: str, method: str = "GET", body: dict | None = None) -> Any:\n    if endpoint != "graphql" and not endpoint.startswith(f"repos/{REPOSITORY}/"):\n'
new_guard = 'def _api(endpoint: str, method: str = "GET", body: dict | None = None) -> Any:\n    repository_endpoint = f"repos/{REPOSITORY}"\n    if (\n        endpoint != "graphql"\n        and endpoint != repository_endpoint\n        and not endpoint.startswith(repository_endpoint + "/")\n    ):\n'
old_adapter = 'def github(path: str, method: str = "GET", body: dict | None = None) -> Any:\n    """Shared authenticated adapter; failed reads never become empty state."""\n    return _api(f"repos/{REPOSITORY}/{path}", method, body)\n'
new_adapter = 'def github(path: str, method: str = "GET", body: dict | None = None) -> Any:\n    """Shared authenticated adapter; failed reads never become empty state."""\n    repository_endpoint = f"repos/{REPOSITORY}"\n    return _api(\n        repository_endpoint if not path else f"{repository_endpoint}/{path}",\n        method,\n        body,\n    )\n'
if text.count(old_guard) != 1:
    raise SystemExit("repository API guard anchor drifted")
if text.count(old_adapter) != 1:
    raise SystemExit("repository adapter anchor drifted")
implementation.write_text(
    text.replace(old_guard, new_guard, 1).replace(old_adapter, new_adapter, 1),
    encoding="utf-8",
)

tests = Path("FHD/tests/test_ci/test_para_pr_integration.py")
text = tests.read_text(encoding="utf-8")
anchor = "NOW = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)\n\n\n@pytest.fixture\n"
regression = '''NOW = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)


def test_github_repository_root_omits_trailing_slash(monkeypatch):
    calls = []

    def api(endpoint, method="GET", body=None):
        calls.append((endpoint, method, body))
        return {"id": integration.REPOSITORY_ID}

    monkeypatch.setattr(integration, "_api", api)
    assert integration.github("") == {"id": integration.REPOSITORY_ID}
    assert calls == [(f"repos/{integration.REPOSITORY}", "GET", None)]


def test_api_guard_accepts_exact_repository_root_and_rejects_prefix_attack(monkeypatch):
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        return SimpleNamespace(
            returncode=0,
            stderr="",
            stdout="HTTP/2 200\\nDate: Tue, 01 Dec 2026 00:00:00 GMT\\n\\n{}",
        )

    monkeypatch.setattr(integration, "_API_CLOCK", SimpleNamespace())
    monkeypatch.setattr(integration.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(integration.subprocess, "run", run)
    endpoint = f"repos/{integration.REPOSITORY}"
    assert integration._api(endpoint) == {}
    assert calls[0][-1] == endpoint
    with pytest.raises(coordination.CoordinationBlocked, match="repository-bound"):
        integration._api(endpoint + "-shadow")


@pytest.fixture
'''
if "test_github_repository_root_omits_trailing_slash" in text:
    raise SystemExit("repository-root regression already exists")
if text.count(anchor) != 1:
    raise SystemExit("integration test anchor drifted")
tests.write_text(text.replace(anchor, regression, 1), encoding="utf-8")

changelog = Path("FHD/CHANGELOG.md")
text = changelog.read_text(encoding="utf-8")
bullet = "- 修复共享工程状态刷新调用仓库根 API 时追加尾斜杠导致 404 的问题；仓库根与子资源继续受精确仓库边界校验，并新增前缀冒充负控。\n"
marker = "## Unreleased\n"
if bullet not in text:
    if marker not in text:
        raise SystemExit("Unreleased changelog anchor missing")
    changelog.write_text(text.replace(marker, marker + bullet, 1), encoding="utf-8")
