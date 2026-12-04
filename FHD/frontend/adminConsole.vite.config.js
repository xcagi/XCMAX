/**
 * XCMAX 管理端独立 Vite 配置：base=/admin/，产物 templates/admin-vue-dist。
 * 入口：admin-console/index.html → admin-console/src/main.ts → frontend/src/main.ts
 */
import { defineConfig } from 'vite'
import { openimAssets } from './vite/openimAssets.js'
import vue from '@vitejs/plugin-vue'
import { routerDevtoolsNullGuard } from './vite/routerDevtoolsGuard.js'
import VueI18n from '@intlify/unplugin-vue-i18n/vite'
import AutoImport from 'unplugin-auto-import/vite'
import Components from 'unplugin-vue-components/vite'
import { ElementPlusResolver } from 'unplugin-vue-components/resolvers'
import path from 'path'
import fs from 'fs'
import { fileURLToPath } from 'url'
import { createAdminConsoleAtAliasPlugin, createWorkflowComponentsAliasPlugin } from './vite.shared-alias.js'
import { resolveViteGitSha } from './vite/build.js'
import { resolveApiBase } from './vite/resolveApiBase.js'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const hostRoot = __dirname
const adminRoot = path.resolve(hostRoot, '../admin-console')
const adminSrc = path.join(adminRoot, 'src')
const hostSrc = path.join(hostRoot, 'src')
const hostConstants = path.join(hostSrc, 'constants')

const API_BASE = resolveApiBase(process.env.VITE_API_BASE)
const devPort = Number(process.env.VITE_DEV_PORT || 5011)

const ADMIN_MODS_ROOT = path.resolve(hostRoot, '../mods')

function modViewsDir(modId) {
  const rel = path.join(modId, 'frontend', 'views')
  const p = path.join(ADMIN_MODS_ROOT, rel)
  if (fs.existsSync(p)) return p
  return p
}

const adminModuleAliases = [
  'constants/adminOperatorNav.ts',
  'constants/personnelModApi.ts',
  'views/XCmaxAdminView.vue',
  'views/AutomationPolicyView.vue',
  'views/DutyRosterGraphView.vue',
  'views/ServerFunctionsView.vue',
  'views/ApprovalHubView.vue',
  'views/EmployeeAutonomyView.vue',
  'components/workflow/DutyRosterGraphPanel.vue',
  'components/workflow/SelfEvolutionLoopRuntimePanel.vue',
  'components/admin/XCmaxAdminAutonomyTab.vue',
  'components/contract/ContractEsignPanel.vue',
  'api/xcmaxAdmin.ts',
  'api/xcmaxOps.ts',
  'api/xcmaxMarketProxy.ts',
  'api/xcmaxEmployeeAutonomy.ts',
  'api/financeLedger.ts',
  'api/contractLifecycle.ts',
  'utils/dutyRosterEmployeeList.ts',
  'utils/automationPolicyLines.ts',
  'utils/marketOverviewMetrics.ts',
  'components/admin/AutomationPolicyPanel.vue',
].flatMap((sub) => {
  const full = path.join(adminSrc, sub)
  const base = sub.replace(/\.(ts|vue)$/, '')
  return [
    { find: `@/${sub}`, replacement: full },
    { find: `@/${base}`, replacement: full },
  ]
})

function buildDevProxy(apiBase) {
  const modstoreBase = (process.env.VITE_MODSTORE_BASE || process.env.XCAGI_MARKET_BASE_URL || 'http://127.0.0.1:8788').replace(/\/$/, '')
  const forwardHost = (proxy) => {
    proxy.on('proxyReq', (proxyReq, req) => {
      const origHost = req.headers['host'] || ''
      if (origHost) {
        proxyReq.setHeader('X-Forwarded-Host', origHost)
      }
    })
  }
  return {
    // 比 /api 更具体：全景页运营线健康 / 自维护 loop 走本地 MODstore，避免 FHD 未挂路由时 404 再跨域打 :8788
    '/api/admin/production-line': {
      target: modstoreBase,
      changeOrigin: true,
      configure: forwardHost,
    },
    '/api/ops': {
      target: modstoreBase,
      changeOrigin: true,
      configure: forwardHost,
    },
    '/api': {
      target: apiBase,
      changeOrigin: true,
      // AIOPEN 虚拟光标走 /api/aiopen/ws，管理端 dev 也必须代理 WebSocket 升级
      ws: true,
      configure: forwardHost,
    },
    '/ws': { target: apiBase, changeOrigin: true, ws: true },
    '/health': { target: apiBase, changeOrigin: true },
    '/xcmax-dashboard': { target: apiBase, changeOrigin: true },
  }
}

export default defineConfig(({ command }) => ({
  root: adminRoot,
  // 管理端与主前端共用 node_modules；必须分开依赖缓存，否则两个 Vite 实例会互相
  // 让对方的 optimize 结果失效，页面反复重载并出现 ERR_ABORTED / 504 Outdated Optimize Dep。
  cacheDir: path.join(hostRoot, 'node_modules', '.vite-admin'),
  plugins: [
    openimAssets(),
    createAdminConsoleAtAliasPlugin(hostRoot),
    createWorkflowComponentsAliasPlugin(hostRoot),
    vue({ template: { compilerOptions: { isCustomElement: tag => tag === 'vue-advanced-chat' } } }),
    // 管理端网页使用严格 CSP（不允许 unsafe-eval）。翻译消息必须在构建期
    // 预编译，否则 vue-i18n 会在登录页通过 new Function 动态编译并白屏。
    VueI18n({
      runtimeOnly: true,
      compositionOnly: true,
      jitCompilation: false,
      dropMessageCompiler: true,
      include: path.resolve(hostRoot, './src/i18n/locales/**/*.json'),
    }),
    AutoImport({ resolvers: [ElementPlusResolver()], dts: false }),
    Components({ resolvers: [ElementPlusResolver({ importStyle: 'css' })], dts: false }),
    routerDevtoolsNullGuard(),
  ],
  define: {
    'import.meta.env.VITE_XCAGI_GIT_SHA': JSON.stringify(resolveViteGitSha(process.env.VITE_XCAGI_GIT_SHA)),
    'import.meta.env.VITE_XCMAX_ADMIN_CONSOLE': JSON.stringify('1'),
    'import.meta.env.VITE_XCMAX_SUNBIRD_CONSOLE': JSON.stringify(''),
    // 仅 dev（:5011）：虚拟光标 WS 直连后端，避免代理层改写 Host 后断长连接；构建产物保持同源
    'import.meta.env.VITE_XCMAX_DEV_WS_BASE': JSON.stringify(command === 'serve' ? API_BASE : ''),
  },
  base: '/admin/',
  resolve: {
    alias: [
      ...adminModuleAliases,
      {
        find: '@/components/admin',
        replacement: path.join(adminSrc, 'components/admin'),
      },
      {
        find: '@/constants/hostViewGlob',
        replacement: path.join(hostConstants, 'hostViewGlob.full.ts'),
      },
      {
        find: '@/constants/modPhysicalViewGlob',
        replacement: path.join(hostConstants, 'modPhysicalViewGlob.full.ts'),
      },
      {
        find: '@/constants/modRouteGlob',
        replacement: path.join(hostConstants, 'modRouteGlob.full.ts'),
      },
      {
        find: '@/data/workflow-employee-docs.json',
        replacement: path.join(hostRoot, 'src/data/workflow-employee-docs.json'),
      },
      {
        find: '@/data/workflow-employees.json',
        replacement: path.join(hostRoot, 'src/data/workflow-employees.json'),
      },
      {
        find: '@admin-console-inject/adminHostRoutes',
        replacement: path.join(adminSrc, 'adminHostRoutes.ts'),
      },
      {
        find: '@admin-console-inject/views/DutyRosterGraphView.vue',
        replacement: path.join(adminSrc, 'views/DutyRosterGraphView.vue'),
      },
      {
        find: '@admin-console-inject/workflow/DutyRosterWorkflowLoopView.vue',
        replacement: path.join(hostSrc, 'components/workflow/DutyRosterWorkflowLoopView.vue'),
      },
      {
        find: '@admin-console-inject/workflow/SelfEvolutionLoopRuntimePanel.vue',
        replacement: path.join(adminSrc, 'components/workflow/SelfEvolutionLoopRuntimePanel.vue'),
      },
      {
        find: '@admin-console-inject/employeeWorkspace/EmployeeWorkspaceLoopConsole.vue',
        replacement: path.join(adminSrc, 'components/workflow/GithubEmployeeWorkspace.vue'),
      },
      {
        find: /^@vue-office\/docx$/,
        replacement: path.join(hostRoot, 'node_modules/@vue-office/docx/lib/v3/index.js'),
      },
      {
        find: /^@vue-office\/pptx$/,
        replacement: path.join(hostRoot, 'node_modules/@vue-office/pptx/lib/v3/index.js'),
      },
      { find: '@host', replacement: hostSrc },
      { find: '@', replacement: hostSrc },
      { find: '@amin', replacement: path.resolve(hostRoot, '../AMIN') },
      {
        // 客服桥接 Mod 自有组件/composable 别名（与主 frontend/vite.config.js 保持一致）
        find: '@mod-frontend/xcagi-customer-service-bridge',
        replacement: path.resolve(hostRoot, '../mods/bridge/xcagi-customer-service-bridge/frontend'),
      },
      {
        find: '@mod-views/xcagi-lan-license-bridge',
        replacement: modViewsDir('xcagi-lan-license-bridge'),
      },
      {
        find: '@mod-views/xcagi-customer-service-bridge',
        replacement: modViewsDir('xcagi-customer-service-bridge'),
      },
      {
        find: '@mod-views/xcagi-approval-bridge',
        replacement: modViewsDir('xcagi-approval-bridge'),
      },
      {
        find: '@mod-views/xcagi-planner-bridge',
        replacement: modViewsDir('xcagi-planner-bridge'),
      },
      {
        find: '@mod-views/xcagi-model-payment-bridge',
        replacement: modViewsDir('xcagi-model-payment-bridge'),
      },
      {
        find: '@mod-views/xcagi-erp-domain-bridge',
        replacement: modViewsDir('xcagi-erp-domain-bridge'),
      },
      {
        find: '@mod-views/xcagi-office-employee-pack-bridge',
        replacement: modViewsDir('xcagi-office-employee-pack-bridge'),
      },
      {
        find: '@mod-views/xcagi-workflow-visualization-bridge',
        replacement: modViewsDir('xcagi-workflow-visualization-bridge'),
      },
      {
        find: '@mod-views/xcagi-core-workflow-employees',
        replacement: modViewsDir('xcagi-workflow-visualization-bridge'),
      },
      { find: 'vue', replacement: path.join(hostRoot, 'node_modules/vue') },
      { find: 'xlsx', replacement: path.join(hostRoot, 'node_modules/xlsx') },
      {
        find: '@vue-flow/core',
        replacement: path.join(hostRoot, 'node_modules/@vue-flow/core'),
      },
      {
        find: '@vue-flow/background',
        replacement: path.join(hostRoot, 'node_modules/@vue-flow/background'),
      },
      {
        find: '@vue-flow/controls',
        replacement: path.join(hostRoot, 'node_modules/@vue-flow/controls'),
      },
      {
        find: '@vue-flow/minimap',
        replacement: path.join(hostRoot, 'node_modules/@vue-flow/minimap'),
      },
      {
        find: '@dagrejs/dagre',
        replacement: path.join(hostRoot, 'node_modules/@dagrejs/dagre'),
      },
      { find: 'mermaid', replacement: path.join(hostRoot, 'node_modules/mermaid') },
      { find: 'vue-router', replacement: path.join(hostRoot, 'node_modules/vue-router') },
      { find: 'pinia', replacement: path.join(hostRoot, 'node_modules/pinia') },
      { find: 'element-plus', replacement: path.join(hostRoot, 'node_modules/element-plus') },
    ],
    dedupe: ['vue', 'vue-router', 'pinia', 'element-plus', 'xlsx'],
  },
  server: {
    host: '0.0.0.0',
    port: devPort,
    proxy: buildDevProxy(API_BASE),
    fs: { allow: [
      adminRoot, hostRoot, path.resolve(hostRoot, '..'),
      path.resolve(hostRoot, '../../成都修茈科技有限公司/MODstore_deploy/market/src'),
    ] },
  },
  preview: {
    host: '0.0.0.0',
    port: devPort,
    proxy: buildDevProxy(API_BASE),
  },
  publicDir: path.join(hostRoot, 'public'),
  esbuild: {
    target: 'esnext',
  },
  worker: {
    format: 'es',
  },
  optimizeDeps: {
    include: ['vue'],
    // mermaid@11 parser uses modern destructuring that breaks chrome87 prebundle target
    exclude: ['mermaid', '@mermaid-js/parser', 'vue-router'],
    esbuildOptions: {
      target: 'esnext',
    },
  },
  build: {
    target: 'esnext',
    outDir: path.resolve(hostRoot, '../templates/admin-vue-dist'),
    emptyOutDir: true,
    assetsDir: 'assets',
    rollupOptions: {
      output: {
        chunkFileNames: 'assets/js/[name]-[hash].js',
        entryFileNames: 'assets/js/[name]-[hash].js',
      },
    },
  },
}))
