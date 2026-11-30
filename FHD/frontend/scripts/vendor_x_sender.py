#!/usr/bin/env python3
"""Rebuild the MIT x-sender 1.4.6 lifecycle patch from its exact npm tarball.

Only scheduler disposal, post-await liveness and the capture-phase blur cleanup
change. Exceptions from a live callback still reject its original promise.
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
        "next": "if(xcagiDisposedSenders.has(this.chat))return false;const e=this.chat.getSelection(),i=e.focusNode,s=this.findNode(i);s&&"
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


def build(source: Path, output: Path) -> str:
    archive = source.read_bytes()
    sri = "sha512-" + base64.b64encode(hashlib.sha512(archive).digest()).decode()
    if sri != UPSTREAM_SRI:
        raise ValueError("Input must be the unmodified npm x-sender@1.4.6 tarball")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as upstream:
        files = {
            member.name: upstream.extractfile(member).read()
            for member in upstream.getmembers() if member.isfile()
        }
    for suffix, module in (("mjs", True), ("umd.js", False)):
        name = f"package/lib/XSender.{suffix}"
        files[name] = patch_source(files[name].decode(), module).encode()
    package = json.loads(files["package/package.json"])
    package["version"] = "1.4.6-xcagi.1"
    files["package/package.json"] = (json.dumps(package, ensure_ascii=False, indent=2) + "\n").encode()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as bundle:
            for name, content in sorted(files.items()):
                entry = tarfile.TarInfo(name)
                entry.size, entry.mode, entry.mtime = len(content), 0o644, 0
                bundle.addfile(entry, io.BytesIO(content))
    return "sha512-" + base64.b64encode(hashlib.sha512(output.read_bytes()).digest()).decode()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="npm pack x-sender@1.4.6 --ignore-scripts")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(json.dumps({"version": "1.4.6-xcagi.1", "integrity": build(args.source, args.output)}))
