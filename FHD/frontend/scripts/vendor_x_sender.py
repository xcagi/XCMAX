#!/usr/bin/env python3
"""Rebuild the MIT x-sender 1.4.6 lifecycle patch from its exact npm tarball.

Scheduler disposal, post-await liveness, malformed browser input normalization and
the capture-phase blur cleanup change. Live callback exceptions still reject.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import re
import tarfile
from pathlib import Path

UPSTREAM_SRI = "sha512-B2aKDunizbkaBHan0MX3cu0Kv6kT7eSRqVQzc2r+7ZqwuiMjOfhz3hyvM+jEvpuQWu5fhTZORWHqtzt368mctw=="
VUE_UPSTREAM_SRI = "sha512-rWsIvozmZkJQLo0aV84YDQkfBf73AlooDZYWskg7I0EMJfLtau5CoPJkJaT76Qkbr9LUCnFIhLiAEFP/bOV/8w=="
# Exact v2.0.3/LICENSE, upstream Git blob 725d560b278c6ef838074be723f2bcf296d3bac8.
VUE_UPSTREAM_LICENSE = """MIT License

Copyright (c) 2025 HeJiaYue520

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
PATCHES = [
    {
        "label": "Retire pending frame tasks before releasing the instance",
        "pattern": "destroy(){this.bus.emit(",
        "next": "destroy(){\n    if (xcagiDisposedSenders.has(this)) return;\n    xcagiDisposedSenders.add(this);\n    const frames = xcagiSenderFrames.get(this);\n    if (frames) {\n      for (const [frame, resolve] of frames) { cancelAnimationFrame(frame); resolve(); }\n      frames.clear();\n      xcagiSenderFrames.delete(this);\n    }\n    this.bus.emit("
    },
    {
        "label": "Cancel scheduler tasks and preserve real callback rejection",
        "pattern": "async nextTick(t){return new Promise(e=>{requestAnimationFrame(()=>{if(!t)return void e();const i=t();i instanceof Promise?i.then(()=>{e()}):e()})})}",
        "next": "async nextTick(callback) {\n    if (xcagiDisposedSenders.has(this)) return;\n    return new Promise((resolve, reject) => {\n      let frames = xcagiSenderFrames.get(this);\n      if (!frames) { frames = new Map(); xcagiSenderFrames.set(this, frames); }\n      const frame = requestAnimationFrame(() => {\n        frames.delete(frame);\n        if (xcagiDisposedSenders.has(this)) { resolve(); return; }\n        try { Promise.resolve(callback?.()).then(() => resolve(), reject); }\n        catch (error) { reject(error); }\n      });\n      frames.set(frame, resolve);\n    });\n  }"
    },
    {
        "label": "Do not resume a disposed reset",
        "pattern": "this.markLastType=\"Write\",await this.chat.nextTick(),this.focusLast(),await ",
        "next": "this.markLastType=\"Write\";await this.chat.nextTick();if(xcagiDisposedSenders.has(this.chat))return;this.focusLast();await "
    },
    {
        "label": "Retain the input continuation boundary outside the return expression",
        "pattern": "const e=this.chat.getSelection(),i=e.focusNode,s=this.findNode(i);return s&&",
        "next": "if(xcagiDisposedSenders.has(this.chat))return false;const e=this.chat.getSelection(),i=e.focusNode;let s=this.findNode(i);if(s&&\"Grid\"===s.type&&0===s.$el.children.length){const xcagiText=s.$el.textContent||\"\";s.renderChildren([{type:\"Write\",text:xcagiText}],false);s=s.children[0];s.focus(xcagiText.length)}s&&"
    },
    {
        "label": "Do not publish input changes after disposal",
        "pattern": ",await this.chat.nextTick(),this.isComposition?",
        "next": ";await this.chat.nextTick();if(xcagiDisposedSenders.has(this.chat))return false;return this.isComposition?"
    },
    {
        "label": "Do not continue a selection replacement after disposal",
        "pattern": "),t=this.chat.getSelection();const e=t.focusNode",
        "next": ");if(xcagiDisposedSenders.has(this.chat))return;t=this.chat.getSelection();const e=t.focusNode"
    },
    {
        "label": "Do not paste after the awaited selection deletion retires",
        "pattern": "),n&&n.length>0?this.insertNodes(n):this.insertText(i)",
        "next": ");if(xcagiDisposedSenders.has(this.chat))return;n&&n.length>0?this.insertNodes(n):this.insertText(i)"
    },
    {
        "label": "Do not launch debounced mention/trigger queries after disposal",
        "pattern": "matchDialog(){const t=this.chatElement.chat.chatEditor",
        "next": "matchDialog(){if(xcagiDisposedSenders.has(this.chatElement.chat))return;const t=this.chatElement.chat.chatEditor",
        "count": 2
    },
    {
        "label": "Reject stale asynchronous mention results",
        "pattern": "if(e===this.matchKey){this.options=i,",
        "next": "if(!xcagiDisposedSenders.has(this.chatElement.chat)&&e===this.matchKey){this.options=i,"
    }
]
STATE = "const xcagiDisposedSenders=new WeakSet();const xcagiSenderFrames=new WeakMap();"


def patch_source(source: str, module: bool) -> str:
    for patch in PATCHES:
        old = patch["pattern"]
        count = source.count(old)
        expected = patch.get("count", 1)
        if count != expected:
            raise ValueError(f'{patch["label"]}: expected {expected} matches, found {count}')
        source = source.replace(old, patch["next"])
    source = STATE + source if module else source.replace('"use strict";', '"use strict";' + STATE, 1)
    # ChatEditor registers blur in capture phase; other listener flags stay intact.
    pattern = re.compile(
        r"destroy\(\)\{this\.bus\.offKeyEvent\(this\.eventKey\),[^}]*"
        r"for\(const (\w+) in (\w+)\)(\w+)\.removeEventListener\(\1,\2\[\1\]\)\}\)\}useComponent"
    )
    matches = list(pattern.finditer(source))
    if len(matches) != 1:
        raise ValueError("Expected exactly one ChatEditor event cleanup")
    match = matches[0]
    key, handlers = match[1], match[2]
    old = f".removeEventListener({key},{handlers}[{key}])"
    new = f'.removeEventListener({key},{handlers}[{key}],"blur"==={key})'
    return source[:match.start()] + match[0].replace(old, new) + source[match.end():]


def read_archive(source: Path, expected_sri: str) -> dict[str, bytes]:
    archive = source.read_bytes()
    sri = "sha512-" + base64.b64encode(hashlib.sha512(archive).digest()).decode()
    if sri != expected_sri:
        raise ValueError("Input must match the exact unmodified upstream npm tarball")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as upstream:
        return {
            member.name: upstream.extractfile(member).read()
            for member in upstream.getmembers() if member.isfile()
        }


def write_archive(files: dict[str, bytes], output: Path) -> str:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as bundle:
            for name, content in sorted(files.items()):
                entry = tarfile.TarInfo(name)
                entry.size, entry.mode, entry.mtime = len(content), 0o644, 0
                bundle.addfile(entry, io.BytesIO(content))
    return "sha512-" + base64.b64encode(hashlib.sha512(output.read_bytes()).digest()).decode()


def build(source: Path, output: Path) -> str:
    files = read_archive(source, UPSTREAM_SRI)
    for suffix, module in (("mjs", True), ("umd.js", False)):
        name = f"package/lib/XSender.{suffix}"
        files[name] = patch_source(files[name].decode(), module).encode()
    package = json.loads(files["package/package.json"])
    package["version"] = "1.4.6-xcagi.2"
    files["package/package.json"] = (json.dumps(package, ensure_ascii=False, indent=2) + "\n").encode()
    return write_archive(files, output)


def replace_exact(source: str, before: str, after: str) -> str:
    if source.count(before) != 1:
        raise ValueError(f"Expected one upstream boundary: {before[:80]}")
    return source.replace(before, after, 1)


def externalize_core(source: str, start: str, end: str, replacement: str) -> str:
    """Remove only the embedded 1.3.3 core; the original Vue component stays byte-identical."""
    if source.count(start) != 1 or source.count(end) != 1:
        raise ValueError("Expected exactly one original embedded editor block")
    first, last = source.index(start), source.index(end)
    if first >= last or '"version","1.3.3"' not in source[first:last].replace(" ", ""):
        raise ValueError("The original embedded editor is not the expected 1.3.3 copy")
    return source[:first] + replacement + source[last:]


def build_vue(source: Path, output: Path) -> str:
    files = read_archive(source, VUE_UPSTREAM_SRI)
    # The published npm archive omitted the upstream MIT notice.
    files["package/LICENSE"] = VUE_UPSTREAM_LICENSE.encode()
    esm = "package/dist/es/XSender/index.js"
    esm_source = externalize_core(
        files[esm].decode(),
        "var _Events, _MentionDialog_instances,",
        "const _sfc_main$4 = /* @__PURE__ */ defineComponent({",
        '\nimport XSender$1 from "x-sender";\n',
    )
    # Original maps are retained as provenance, but no longer describe this packaging.
    files[esm] = replace_exact(esm_source, "//# sourceMappingURL=index.js.map\n", "").encode()
    umd = "package/dist/umd/index.js"
    script = files[umd].decode()
    script = externalize_core(
        script, "var Vu,$u,Au,Du,", "const uf=Uc(t.defineComponent({",
        "const df=xcagiNativeXSender;",
    )
    for before, after in (
        ('require("@element-plus/icons-vue"))', 'require("@element-plus/icons-vue"),require("x-sender"))'),
        ('["exports","vue","@element-plus/icons-vue"]', '["exports","vue","@element-plus/icons-vue","x-sender"]'),
        (".ElementPlusX={},e.Vue,e.iconsVue)", ".ElementPlusX={},e.Vue,e.iconsVue,e.XSender)"),
        ('function(e,t,o){"use strict";', 'function(e,t,o,xcagiNativeXSender){"use strict";'),
    ):
        script = replace_exact(script, before, after)
    files[umd] = replace_exact(script, "//# sourceMappingURL=index.js.map\n", "").encode()
    package = json.loads(files["package/package.json"])
    package["version"] = "2.0.3+xcagi.1"
    files["package/package.json"] = (json.dumps(package, ensure_ascii=False, indent=2) + "\n").encode()
    return write_archive(files, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="npm pack x-sender@1.4.6 --ignore-scripts")
    parser.add_argument("output", type=Path)
    parser.add_argument("--vue-package", action="store_true", help="Bind Vue 2.0.3 to its declared locked x-sender dependency")
    args = parser.parse_args()
    builder = build_vue if args.vue_package else build
    version = "2.0.3+xcagi.1" if args.vue_package else "1.4.6-xcagi.2"
    print(json.dumps({"version": version, "integrity": builder(args.source, args.output)}))
