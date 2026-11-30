from __future__ import annotations

import json
from pathlib import Path


VENDOR = Path("FHD/frontend/scripts/vendor_x_sender.py")
TEST = Path("FHD/frontend/src/utils/xSenderLifecycle.test.ts")
README = Path("FHD/frontend/README.md")
GROWTH = Path("config/source_growth_reviews.json")
CHANGELOG = Path("FHD/CHANGELOG.md")
CHAT_VIEW = "FHD/frontend/src/views/ChatView.vue"


def replace_exact(path: Path, before: str, after: str) -> None:
    source = path.read_text(encoding="utf-8")
    count = source.count(before)
    if count != 1:
        raise SystemExit(f"{path}: expected one exact boundary, found {count}: {before[:100]!r}")
    path.write_text(source.replace(before, after, 1), encoding="utf-8")


replace_exact(
    VENDOR,
    "Only scheduler disposal, post-await liveness and the capture-phase blur cleanup\nchange. Exceptions from a live callback still reject its original promise.",
    "Scheduler disposal, post-await liveness, malformed browser input normalization and\nthe capture-phase blur cleanup change. Live callback exceptions still reject.",
)
replace_exact(
    VENDOR,
    '"next": "if(xcagiDisposedSenders.has(this.chat))return false;const e=this.chat.getSelection(),i=e.focusNode,s=this.findNode(i);s&&"',
    '"next": "if(xcagiDisposedSenders.has(this.chat))return false;const e=this.chat.getSelection(),i=e.focusNode;let s=this.findNode(i);if(s&&\\"Grid\\"===s.type&&0===s.$el.children.length){const xcagiText=s.$el.textContent||\\"\\";s.renderChildren([{type:\\"Write\\",text:xcagiText}],false);s=s.children[0];s.focus(xcagiText.length)}s&&"',
)
replace_exact(
    VENDOR,
    'package["version"] = "1.4.6-xcagi.1"',
    'package["version"] = "1.4.6-xcagi.2"',
)
replace_exact(
    VENDOR,
    'version = "2.0.3+xcagi.1" if args.vue_package else "1.4.6-xcagi.1"',
    'version = "2.0.3+xcagi.1" if args.vue_package else "1.4.6-xcagi.2"',
)

TEST_CASE = r'''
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

'''
replace_exact(
    TEST,
    "  it.each(['throw', 'reject'] as const)('propagates a live callback %s instead of swallowing it', async mode => {",
    TEST_CASE + "  it.each(['throw', 'reject'] as const)('propagates a live callback %s instead of swallowing it', async mode => {",
)

replace_exact(README, "`1.4.6-xcagi.1` 生命周期补丁", "`1.4.6-xcagi.2` 生命周期补丁")
replace_exact(
    README,
    "它在销毁前取消待执行帧，并在重置、输入和选区替换的异步恢复点停止已销毁实例；正常回调异常仍沿原 Promise 拒绝。",
    "它在销毁前取消待执行帧，在重置、输入和选区替换的异步恢复点停止已销毁实例，并在浏览器或自动化把受管理 Grid 直接替换为纯文本时先恢复 Write 节点结构；正常回调异常仍沿原 Promise 拒绝。",
)

data = json.loads(GROWTH.read_text(encoding="utf-8"))
matches: list[dict[str, object]] = []


def walk(value: object) -> None:
    if isinstance(value, dict):
        if value.get("base_file") == CHAT_VIEW and "head_blob" in value:
            matches.append(value)
        for child in value.values():
            walk(child)
    elif isinstance(value, list):
        for child in value:
            walk(child)


walk(data)
if len(matches) != 1:
    raise SystemExit(f"expected one ChatView growth request, found {len(matches)}")
review = matches[0]
if review.get("base_blob") != "e680f0387fd7412d351074d38c86206da020b8f7":
    raise SystemExit("ChatView growth base blob drifted")
if review.get("before_lines") != 1206:
    raise SystemExit("ChatView growth base line count drifted")
if review.get("head_blob") != "2051504a6c56fc922b890051334e6ffd449b6fee":
    raise SystemExit("ChatView recorded head blob drifted")
if review.get("after_lines") != 1277:
    raise SystemExit("ChatView recorded line count drifted")
review["head_blob"] = "3d2f9f84be21b54f1cf31430fa97da40b77062b7"
review["after_lines"] = 1299
GROWTH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

entry = (
    "- 修复原生 XSender 在浏览器或自动化直接替换 contenteditable Grid 时访问缺失 childNodes 的异常；"
    "输入事件继续前恢复受管理的 Write 节点，并增加生命周期与冷/热启动回归。"
)
changelog = CHANGELOG.read_text(encoding="utf-8")
if entry in changelog:
    raise SystemExit("changelog entry already exists")
if not changelog.startswith("## Unreleased\n"):
    raise SystemExit("changelog no longer starts with Unreleased")
CHANGELOG.write_text(changelog.replace("## Unreleased\n", f"## Unreleased\n{entry}\n", 1), encoding="utf-8")
