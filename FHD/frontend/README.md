# XCAGI 前端

Vue、Vite 与 TypeScript 的宿主前端。依赖版本、Node 版本和脚本以 [package.json](package.json) 与锁文件为准；Node 要求至少 22.13.0。

```bash
cd FHD/frontend
npm ci
npm run dev
npm run type-check:build
npm test
npm run test:coverage
npm run test:e2e
```

开发服务器、API 代理和构建模式以 [vite.config.js](vite.config.js) 为准；使用 `VITE_API_BASE` 配置 API 地址。构建命令 `npm run build` 使用 generic 模式，`npm run build:full` 构建完整模式，严格类型检查后构建可使用 `npm run build:strict`。

覆盖率门槛和测量入口见 [覆盖率与棘轮](../docs/reports/COVERAGE_RAMP.md)。桌面交付、认证和 Mod 权限以 [文档索引](../docs/SSOT_INDEX.md) 指向的维护文档及对应代码为准。

聊天输入复用 [Element Plus X](https://github.com/element-plus-x/Element-Plus-X/tree/v2.0.3) 的 `vue-element-plus-x@2.0.3` `XSender`（MIT），底层为 [x-sender](https://github.com/WengJianFei/x-sender) `1.4.6`（MIT）。宿主仅负责原会话草稿、纯文本同步、输入法与 Tab 焦点导航保护、无障碍属性和原输入区尺寸、字体及焦点环；依赖精确版本与完整性由锁文件记录。

`compat-x-sender.tgz` 是同一上游 `x-sender@1.4.6` 的 `1.4.6-xcagi.2` 生命周期补丁，原 LICENSE、类型和 CSS 保持原件。它在销毁前取消待执行帧，在重置、输入和选区替换的异步恢复点停止已销毁实例，并在浏览器或自动化把受管理 Grid 直接替换为纯文本时先恢复 Write 节点结构；正常回调异常仍沿原 Promise 拒绝。`scripts/vendor_x_sender.py` 列出 ESM/UMD 的精确替换，校验原 npm SHA-512 并可确定性重建：

```bash
npm pack x-sender@1.4.6 --ignore-scripts
python3 scripts/vendor_x_sender.py x-sender-1.4.6.tgz compat-x-sender.tgz
```

`compat-vue-element-plus-x.tgz` 保留官方 `2.0.3` Vue 组件、样式、类型与其余发布文件，版本元数据为 `2.0.3+xcagi.1`。原 ES/UMD 包内嵌了 `x-sender@1.3.3`，没有使用已声明的依赖；补丁仅移除此旧副本，让原组件导入锁定的 `x-sender@1.4.6` 生命周期修复。未更换 Vue 组件或延迟卸载，也不屏蔽其事件或异常。原包缺少的 MIT 文件从官方 `v2.0.3/LICENSE` 原文补入；脚本固定其来源 Git blob 和原 npm SHA-512。UMD 独立脚本消费者须先加载同一 `x-sender` 依赖。两种格式的过期 source-map 引用已移除，原 map 文件仍保留。

```bash
npm pack vue-element-plus-x@2.0.3 --ignore-scripts
python3 scripts/vendor_x_sender.py vue-element-plus-x-2.0.3.tgz compat-vue-element-plus-x.tgz --vue-package
```
