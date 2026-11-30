#!/usr/bin/env node
/**
 * 轻量 E2E 设备代理：WebSocket 连接 DevFleet，接收 execute_task，
 * 克隆工作区并等待 auto-touch / Trae 改码，完成后 commit + push。
 * 用于 npm run e2e:loop -- --auto-touch 在无桌面代理在线时保底闭环。
 */
import { execFile, spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { isAbsolute, join, resolve } from 'node:path';
import { promisify } from 'node:util';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { createRequire } from 'node:module';
import { probeTools } from './tool_preflight.mjs';
import {
  ARK_AGENT_PLAN_MODEL,
  checkIncidentExecutionBudget,
  classifyAgentPlanError,
  classifyModelError,
  codexExecutionConfig,
  codexModelCandidates,
  createModelAvailability,
  formatModelsTried,
  insertBeforeLoopContext,
  modelCandidatesFromPrompt,
  modelGatewayEnabled,
  probeAgentPlan,
  resolveCodexAuth,
  runCodexBudgetedAttempt,
  runWithModelFallback,
} from './codex_model_gateway.mjs';
import { createCredentialVault, parseCredentialGrant } from './credential_vault.mjs';
import { createReceiptOutbox, createParaReportOutbox, requestManagedParaSession } from './control_receipt_outbox.mjs';
import { sourceIdentity } from './control_git_handoff.mjs';
import { candidateBaseSha, candidateMode, exportCandidate, githubReadEnv } from './github_para_candidate.mjs';
import { isOpenCodeReady, OPENCODE_CREDENTIAL_ISOLATION, openCodeExecutable, runOpenCodeAgent } from './opencode_agent.mjs';
import { bindWorkspaceTask, requireWorkspaceCandidate } from './strategic_workspace_controller.mjs';
import { reportOnlyPatchInstruction, writeReportOnlyPatch, writeTaskMetadata } from './report_only_patch.mjs';
import { cliResult, runCodexCli, streamCliOutput } from './cli_output_stream.mjs';
import {
  describeCodexFailure,
  describeTraeFailure,
  parseTraeStream,
} from './trae_failover.mjs';
import {
  activeTaskId,
  enqueueByPriority,
} from './para_queue_policy.mjs';
import {
  effectiveToolName,
  forcedToolName,
  pausedByOpenCodePolicy,
  isToolFallbackEligible,
  removeOwnWorkspace,
  requestedToolName,
  resetWorkspaceForNextTool,
  supportedToolNames,
  toolAttemptPlan,
  toolFallbackMode,
  withFailureCleanup,
} from './e2e_agent_runtime_policy.mjs';
import {
  buildPushedPrRequest,
  describePushedPrFailure,
  ensurePullRequestForPushedBranch,
  parseGithubRepoFull,
  readGithubRepositoryIdentity,
  requirePrUrlAfterPush,
  shouldOpenPrForPushedTask,
} from './pushed_branch_pr.mjs';

const require = createRequire(import.meta.url);
const WebSocket = require('ws');

const execFileAsync = promisify(execFile);

const credentialVault = createCredentialVault({ actor: 'para_e2e_agent' });
const token = credentialVault.getCredential('DEVFLEET_DEVICE_TOKEN', {
  taskId: 'agent-session', purpose: 'para_device_ws', fallback: resolveDeviceToken, required: true,
});
// Model children receive only their model authentication; prompt grants may only narrow it.
const toolEnv = (prompt, tool) => credentialVault.childEnv(process.env, parseCredentialGrant(prompt), { tool });
const workspaceTaskGrants = new WeakMap();
const apiBase = (process.env.DEVFLEET_API_URL || 'http://localhost:3001').replace(/\/$/, '');
const workspaceRoot = process.env.DEVFLEET_WORKSPACE_ROOT || '/tmp/devfleet-e2e/agent-workspace';
const bareRepo = process.env.DEVFLEET_BARE_REPO || '/Users/a4243342/XCMAX-runtime/devfleet-bare.git';
const wsUrl = `${apiBase.replace(/^http/, 'ws')}/ws/device?token=${encodeURIComponent(token)}`;
const toolCommandTimeoutMs = (() => {
  const raw = process.env.DEVFLEET_AI_AGENT_TIMEOUT_MS?.trim();
  const parsed = raw ? Number.parseInt(raw, 10) : NaN;
  if (Number.isFinite(parsed) && parsed > 0) return parsed;
  return 900_000;
})();
const gitCommandTimeoutMs = (() => {
  const raw = process.env.DEVFLEET_GIT_TIMEOUT_MS?.trim();
  const parsed = raw ? Number.parseInt(raw, 10) : NaN;
  if (Number.isFinite(parsed) && parsed > 0) return parsed;
  return 900_000;
})();
applyNoProxyDefaults([apiBase, process.env.DEVFLEET_REPO_URL || '', bareRepo]);

function applyNoProxyDefaults(values = []) {
  const defaults = [
    'localhost',
    '127.0.0.1',
    '::1',
    '.local',
    '*.local',
    '10.0.0.0/8',
    '172.16.0.0/12',
    '192.168.0.0/16',
    '169.254.0.0/16',
    'fc00::/7',
    'fe80::/10',
  ];
  const entries = `${process.env.NO_PROXY || ''},${process.env.no_proxy || ''}`
    .split(',')
    .map((entry) => entry.trim())
    .filter(Boolean);
  for (const entry of defaults) appendUniqueNoProxy(entries, entry);
  for (const value of values) {
    const host = lanHostFromConnectionValue(value);
    if (host) appendUniqueNoProxy(entries, host);
  }
  const merged = entries.join(',');
  process.env.NO_PROXY = merged;
  process.env.no_proxy = merged;
}

function appendUniqueNoProxy(entries, entry) {
  if (!entries.some((existing) => existing.toLowerCase() === entry.toLowerCase())) {
    entries.push(entry);
  }
}

function lanHostFromConnectionValue(value) {
  const token = String(value || '').trim();
  if (!token) return null;
  if (token.startsWith('git@')) {
    const host = token.slice(4).split(':')[0];
    return isLanHost(host) ? host : null;
  }
  try {
    const host = new URL(token).hostname;
    return isLanHost(host) ? host : null;
  } catch {
    return null;
  }
}

function isLanHost(host) {
  const normalized = String(host || '').replace(/^\[/, '').replace(/\]$/, '').toLowerCase();
  if (!normalized || normalized === 'localhost' || normalized.endsWith('.local')) return true;
  const parts = normalized.split('.').map((part) => Number.parseInt(part, 10));
  if (parts.length === 4 && parts.every((part) => Number.isInteger(part) && part >= 0 && part <= 255)) {
    return parts[0] === 10
      || parts[0] === 127
      || (parts[0] === 169 && parts[1] === 254)
      || (parts[0] === 172 && parts[1] >= 16 && parts[1] <= 31)
      || (parts[0] === 192 && parts[1] === 168);
  }
  return normalized === '::1'
    || normalized.startsWith('fc')
    || normalized.startsWith('fd')
    || normalized.startsWith('fe80:');
}

function resolveAgentConfig() {
  const paths = [
    join(homedir(), 'Library/Application Support/com.devfleet.desktop/agent.json'),
    join(homedir(), 'Library/Application Support/com.devfleet.app/agent.json'),
  ];
  for (const path of paths) {
    if (!existsSync(path)) continue;
    try {
      return JSON.parse(readFileSync(path, 'utf8'));
    } catch {
      // ignore
    }
  }
  return null;
}

function resolveCursorAgentBin() {
  if (process.env.DEVFLEET_CURSOR_AGENT?.trim()) {
    return process.env.DEVFLEET_CURSOR_AGENT.trim();
  }
  const local = join(homedir(), '.local/bin/agent');
  if (existsSync(local)) return local;
  return 'agent';
}

function resolveCodexAgentBin() {
  const configured = process.env.DEVFLEET_CODEX_AGENT?.trim();
  if (configured) {
    const isPath = configured.includes('/') || configured.includes('\\');
    if (!isPath || existsSync(configured)) return configured;
  }
  const candidates = [
    '/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex',
    join(homedir(), '.local/bin/codex'),
    join(homedir(), 'XCMAX-runtime/harmony/command-line-tools/tool/node/bin/codex'),
    '/Applications/Codex.app/Contents/Resources/codex',
  ];
  for (const candidate of candidates) {
    if (existsSync(candidate)) return candidate;
  }
  return 'codex';
}

function cursorAgentAvailable() {
  const bin = resolveCursorAgentBin();
  if (bin.includes('/') || bin.includes('\\')) return existsSync(bin);
  return true;
}

function resolveTraeAgentBin() {
  if (process.env.DEVFLEET_TRAE_AGENT?.trim()) {
    return process.env.DEVFLEET_TRAE_AGENT.trim();
  }
  const candidates = [
    join(homedir(), '.local/bin/trae-cli'),
    join(homedir(), '.local/share/trae-cli/trae-cli'),
    join(homedir(), '.local/bin/trae-agent'),
    join(homedir(), '.local/bin/ta'),
  ];
  for (const c of candidates) if (existsSync(c)) return c;
  return 'trae-cli';
}

function traeAgentAvailable() {
  const bin = resolveTraeAgentBin();
  if (bin.includes('/') || bin.includes('\\')) return existsSync(bin);
  return true;
}

function codexAgentAvailable() {
  const bin = resolveCodexAgentBin();
  if (bin.includes('/') || bin.includes('\\')) return existsSync(bin);
  return true;
}

async function runCursorAgent(taskDir, prompt, log) {
  const agentBin = resolveCursorAgentBin();
  const run = execFileAsync(
    agentBin,
    ['-p', '--force', '--trust', '--output-format', 'stream-json', '--stream-partial-output', '--', prompt],
    {
      cwd: taskDir,
      maxBuffer: 10 * 1024 * 1024,
      timeout: toolCommandTimeoutMs,
      env: toolEnv(prompt, 'cursor'),
    },
  );
  streamCliOutput(run.child, 'cursor', log);
  const { stdout, stderr } = await run;
  return cliResult(stdout) || stderr.trim();
}

async function runTraeAgent(taskDir, prompt, log) {
  const traeBin = resolveTraeAgentBin();
  const permMode = process.env.DEVFLEET_TRAE_PERMISSION_MODE?.trim() || 'bypass_permissions';
  const args = [
    '--print',
    '--output-format',
    'stream-json',
    '--permission-mode',
    permMode,
  ];
  if (process.env.DEVFLEET_TRAE_YOLO !== '0') args.push('--yolo');
  args.push(prompt);
  const run = execFileAsync(
    traeBin,
    args,
    {
      cwd: taskDir,
      maxBuffer: 10 * 1024 * 1024,
      timeout: toolCommandTimeoutMs,
      env: toolEnv(prompt, 'trae'),
    },
  );
  streamCliOutput(run.child, 'trae', log);
  const { stdout, stderr } = await run;
  const combined = (stdout || stderr || '').trim();
  const structured = parseTraeStream(stdout);
  if (structured.error) {
    const error = new Error(structured.error);
    error.stdout = stdout;
    error.stderr = stderr;
    throw error;
  }
  return structured.output || combined;
}

// 模型网关：探活结果进程内缓存（TTL），派单前探活一次，后续同进程任务复用。
const codexModelAvailability = createModelAvailability({
  ttlMs: positiveIntEnv('DEVFLEET_CODEX_MODEL_PROBE_TTL_MS', 10 * 60_000),
});
// taskDir -> 最近一次模型尝试摘要（codex_models_tried=...），用于失败回写工单。
const codexModelAttemptsByTaskDir = new Map();
const taskExecutionReceipts = new WeakMap();
const taskExecutionReceiptsRecorded = new WeakSet();
const taskExecutionStarted = new WeakSet();
const taskSignals = new WeakMap();
const codexBinaryVersions = new Map();
const agentShutdown = new AbortController();
const taskRuns = new Map();
const pendingCancellations = new Map();
const executionKey = task => JSON.stringify([task?.task_id, task?.subtask_id, task?.attempt]);
const taskSignal = task => taskSignals.get(task) || taskRuns.get(executionKey(task))?.signal || agentShutdown.signal;

function requestTaskCancellation(message) {
  if (!/^[0-9a-f]{64}$/.test(message?.cancellation_id || '')
      || !message.task_id || !message.subtask_id || !message.device_id
      || !Number.isSafeInteger(message.attempt) || message.attempt < 1
      || (process.env.XCMAX_CONTROL_DEVICE_ID && message.device_id !== process.env.XCMAX_CONTROL_DEVICE_ID)) return;
  const key = executionKey(message);
  const run = taskRuns.get(key);
  if (!run) { pendingCancellations.set(key, message); return; }
  if (!paraReports.handles(run.task) || taskToolName(run.task) !== 'codex') return;
  if (run.cancellation && run.cancellation.cancellation_id !== message.cancellation_id) return;
  run.cancellation = message;
  run.controller.abort(new Error('remote_task_cancelled'));
}

async function reportTaskCancellation(run) {
  if (!run.cancellation) return;
  const receipt = taskExecutionReceipts.get(run.task);
  if ((run.executor && run.executor !== 'codex') || /stop_failed/.test(receipt?.reason || '')) {
    await postTaskReport(run.task, { status: 'running', progress: 0,
      content: 'executor_stop_unverified: original attempt retained; no automatic replay' });
    return;
  }
  // This is called only after handleTask and its cleanup have settled. The Codex
  // adapter waits for native close and process-tree termination before returning.
  await postTaskReport(run.task, { status: 'cancelled', progress: 0, content: JSON.stringify({
    source: 'para_task_cancellation', cancellation_id: run.cancellation.cancellation_id,
    task_id: run.task.task_id, subtask_id: run.task.subtask_id, attempt: run.task.attempt,
    status: run.executionStarted ? 'stopped' : 'not_started', process_stopped: true,
    execution_started: run.executionStarted, effects: 'requires_original_workspace_reconciliation',
    workspace_preserved: true, completed_at: new Date().toISOString(),
  }) });
}

function positiveIntEnv(name, fallback) {
  const parsed = Number.parseInt(process.env[name]?.trim() || '', 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

async function spawnCodexOnce(cwd, prompt, { args, env, log, timeoutMs = toolCommandTimeoutMs,
  signal = agentShutdown.signal, onReceipt }) {
  const executable = resolveCodexAgentBin();
  const identity = JSON.stringify([executable, env.PATH || '']);
  if (!codexBinaryVersions.has(identity)) {
    codexBinaryVersions.set(identity, probeTools({ codex: executable }).then(result => result.codex));
  }
  const observed = await codexBinaryVersions.get(identity);
  const result = await runCodexCli({ executable, cwd, prompt, args, env, log, timeoutMs,
    signal, cliVersion: observed?.ok ? observed.version || null : null,
    versionCheckedAt: observed?.checked_at || null });
  onReceipt?.(result);
  return result;
}

async function probeCodexModel(model, env, providerArgs = [], signal = agentShutdown.signal, onReceipt) {
  const result = await spawnCodexOnce(
    tmpdir(),
    'Health check. Reply with exactly: OK',
    {
      args: ['exec', '--sandbox', 'read-only', '--ephemeral', '--skip-git-repo-check', ...providerArgs, '-m', model, '-'],
      env,
      signal, onReceipt,
      timeoutMs: positiveIntEnv('DEVFLEET_CODEX_MODEL_PROBE_TIMEOUT_MS', 90_000),
    },
  );
  return { ...result, executionStarted: false, receipt: { ...result.receipt, purpose: 'read_only_probe' } };
}

async function runCodexAgent(taskDir, prompt, log = () => {}, reportOnly = false, signal = agentShutdown.signal, onReceipt) {
  const isReportOnly = reportOnly || String(prompt || '').toLowerCase().includes('modstore_report_only=1');
  const execution = codexExecutionConfig({ prompt, reportOnly: isReportOnly });
  const codexEnv = toolEnv(prompt, 'codex');
  const invoke = (model, env, providerArgs = []) => runCodexBudgetedAttempt({
    execution: { ...execution, args: [...execution.args, ...providerArgs] }, model, log,
    run: (args) => spawnCodexOnce(taskDir, prompt, { args, env, log, signal, onReceipt }),
  });
  if (process.env.PARA_PLATFORM_MODEL) {
    if (!codexEnv.CODEX_API_KEY) throw new Error('platform_model_credential_not_granted');
    const candidates = (process.env.PARA_PLATFORM_MODEL_CANDIDATES || process.env.PARA_PLATFORM_MODEL).split(',');
    const keyring = JSON.parse(process.env.PARA_PLATFORM_APPROVED_KEYRING || '{}');
    const modelEnv = model => ({ ...codexEnv, CODEX_API_KEY: keyring[model] || codexEnv.CODEX_API_KEY });
    const isAgentPlan = model => process.env.PARA_PLATFORM_AGENT_PLAN_FIRST === '1' && model === ARK_AGENT_PLAN_MODEL;
    const providerArgs = model => isAgentPlan(model) ? ['-c', 'model_provider="volcengine-agent-plan"'] : [];
    if (candidates.length === 1 && !isAgentPlan(candidates[0])) return invoke(candidates[0], modelEnv(candidates[0]));
    // Only retry a read-only probe. Once the real task starts, preserve its effects for reconciliation.
    const preflight = await runWithModelFallback({
      candidates,
      availability: codexModelAvailability, readOnlyProbe: true,
      runAttempt: model => isAgentPlan(model)
        ? probeAgentPlan({
          key: modelEnv(model).CODEX_API_KEY,
          runProbe: (url, probeToken) => probeCodexModel(model, { ...modelEnv(model), CODEX_API_KEY: probeToken }, [
            ...providerArgs(model), '-c', `model_providers.volcengine-agent-plan.base_url="${url}"`,
          ], signal, onReceipt),
        })
        : probeCodexModel(model, modelEnv(model), [], signal, onReceipt),
      classify: (output, model) => isAgentPlan(model) ? classifyAgentPlanError(output) : classifyModelError(output),
      log,
    });
    codexModelAttemptsByTaskDir.set(taskDir, formatModelsTried(preflight.attempts));
    if (!preflight.ok) return preflight;
    return invoke(preflight.model, modelEnv(preflight.model), providerArgs(preflight.model));
  }
  if (!modelGatewayEnabled()) {
    // Disabling fallback does not erase an explicit role's selected model.
    const model = modelCandidatesFromPrompt(prompt)[0]
      || (isReportOnly ? process.env.DEVFLEET_CODEX_REVIEW_MODEL?.trim() : '');
    return invoke(model, codexEnv);
  }
  // 密钥库（#2416）决定子进程可见的密钥；网关只在其结果上选择 API Key / ChatGPT 登录。
  const auth = resolveCodexAuth(codexEnv);
  const candidates = codexModelCandidates({ env: process.env, prompt, reportOnly: isReportOnly });
  log(`codex model gateway: ${auth.label} candidates=${candidates.join('>')}`, auth.mode === 'api_key' ? 'info' : 'warn');
  let selected = candidates;
  if (process.env.DEVFLEET_CODEX_MODEL_PROBE !== '0') {
    const probe = await runWithModelFallback({
      candidates, availability: codexModelAvailability, readOnlyProbe: true,
      runAttempt: model => probeCodexModel(model, auth.childEnv, [], signal, onReceipt), log,
    });
    codexModelAttemptsByTaskDir.set(taskDir, formatModelsTried(probe.attempts));
    if (!probe.ok) return probe;
    selected = [probe.model];
  }
  // Real work is invoked at most once, even when a provider fails after applying a patch.
  const result = await runWithModelFallback({
    candidates: selected, availability: codexModelAvailability,
    runAttempt: model => invoke(model, auth.childEnv), log,
  });
  const tried = formatModelsTried(result.attempts);
  codexModelAttemptsByTaskDir.set(taskDir, tried);
  if (execution.receipt && result.attempts.every((attempt) => attempt.status === 'skipped')) {
    log(`incident_execution_budget_receipt=${JSON.stringify({
      ...execution.receipt, status: 'no_available_model', application_scope: 'context_gate',
    })}`, 'warn');
  }
  log(`codex model gateway result: model=${result.model || 'none'} ${tried}${result.exhausted ? ' (候选耗尽)' : ''}`, result.ok ? 'info' : 'warn');
  return result;
}

function taskOutputLog(ws, task) {
  return (content, level = 'info') => send(ws, {
    type: 'task_log',
    task_id: task.task_id,
    subtask_id: task.subtask_id,
    content: `[e2e-agent] ${content}`.slice(0, 4000),
    level,
  });
}

/** 失败文案前缀：把尝试过的模型写在最前面，避免后续截断丢失。 */
function codexModelsTriedPrefix(taskDir) {
  const tried = codexModelAttemptsByTaskDir.get(taskDir);
  return tried ? `[${tried}] ` : '';
}

function resolveClaudeAgentBin() {
  if (process.env.DEVFLEET_CLAUDE_AGENT?.trim()) {
    return process.env.DEVFLEET_CLAUDE_AGENT.trim();
  }
  const candidates = [
    join(homedir(), '.local/bin/claude'),
    join(homedir(), '.claude/local/claude'),
    '/opt/homebrew/bin/claude',
    '/usr/local/bin/claude',
  ];
  for (const c of candidates) if (existsSync(c)) return c;
  return 'claude';
}

function claudeAgentAvailable() {
  const bin = resolveClaudeAgentBin();
  if (bin.includes('/') || bin.includes('\\')) return existsSync(bin);
  return true;
}

// 用本地 Claude Code CLI 在工作区自动改码（headless，自动接受文件编辑）。
// 必须显式关 stdin：claude -p 默认 wait for stdin 3s 后 proceed without it，
// 但 execFile 留着 pipe 开着 claude 会一直挂起；用 spawn + stdin.end() 立刻解锁。
async function runClaudeAgent(taskDir, prompt, log) {
  const claudeBin = resolveClaudeAgentBin();
  const permMode = process.env.DEVFLEET_CLAUDE_PERMISSION_MODE?.trim() || 'acceptEdits';
  return new Promise((resolve, reject) => {
    const child = spawn(
      claudeBin,
      ['-p', '--output-format', 'stream-json', '--verbose', '--include-partial-messages', '--permission-mode', permMode, '--', prompt],
      { cwd: taskDir, env: toolEnv(prompt, 'claude_code'), stdio: ['pipe', 'pipe', 'pipe'] },
    );
    let stdout = '';
    let stderr = '';
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      child.kill('SIGTERM');
      setTimeout(() => { if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL'); }, 3000).unref();
    }, toolCommandTimeoutMs);
    child.stdout.setEncoding('utf8').on('data', (chunk) => {
      stdout = (stdout + chunk).slice(-10 * 1024 * 1024);
    });
    child.stderr.setEncoding('utf8').on('data', (chunk) => {
      stderr = (stderr + chunk).slice(-10 * 1024 * 1024);
    });
    child.on('error', (err) => { clearTimeout(timer); reject(err); });
    child.on('close', (code, signal) => {
      clearTimeout(timer);
      const output = cliResult(stdout) || stderr.trim();
      if (timedOut) {
        reject(new Error(`Claude CLI timeout after ${toolCommandTimeoutMs}ms${output ? `: ${output.slice(-1000)}` : ''}`));
        return;
      }
      if (code !== 0) {
        reject(new Error(`Claude CLI exited with code ${code}${signal ? ` signal ${signal}` : ''}: ${(stdout || stderr || '').slice(-2000)}`));
        return;
      }
      resolve(output);
    });
    streamCliOutput(child, 'claude_code', log);
    child.stdin.end();
  });
}

function toolAvailable(tool) {
  if (tool === 'opencode') return isOpenCodeReady();
  if (tool === 'trae') return traeAgentAvailable();
  if (tool === 'claude_code') return claudeAgentAvailable();
  if (tool === 'cursor') return process.env.DEVFLEET_E2E_CURSOR !== '0' && cursorAgentAvailable();
  if (tool === 'codex') return codexAgentAvailable();
  return false;
}

function runToolOnce(tool, taskDir, prompt, log, reportOnly, workspaceGrant, runAgent = runOpenCodeAgent,
  signal = agentShutdown.signal, onReceipt) {
  if (tool === 'opencode') {
    const remainingMs = workspaceGrant ? Date.parse(workspaceGrant.deadline) - Date.now() : Infinity;
    if (workspaceGrant && (!Number.isFinite(remainingMs) || remainingMs <= 0)) {
      throw Object.assign(new Error('workspace_phase_deadline_expired'),
        { stderr: 'workspace_phase_deadline_expired', executionStarted: false });
    }
    return runAgent(taskDir, prompt, {
      env: workspaceGrant?.modelEnv || toolEnv(prompt, tool),
      timeoutMs: Math.min(toolCommandTimeoutMs, workspaceGrant?.timeoutMs ?? Infinity, remainingMs), reportOnly, log,
    });
  }
  if (tool === 'trae') return runTraeAgent(taskDir, prompt, log);
  if (tool === 'claude_code') return runClaudeAgent(taskDir, prompt, log);
  if (tool === 'cursor') return runCursorAgent(taskDir, prompt, log);
  return runCodexAgent(taskDir, prompt, log, reportOnly, signal, onReceipt);
}

// 失败摘要只取工具自己的 stdout/stderr 尾部，不取 err.message（execFile 会把整段 prompt 拼进去）。
function describeToolError(tool, err) {
  if (tool === 'trae') {
    const failure = describeTraeFailure(err);
    return { summary: failure.summary, raw: failure.raw || failure.summary.toLowerCase() };
  }
  if (tool === 'claude_code') {
    const summary = String(err instanceof Error ? err.message : err).slice(-800);
    return { summary, raw: summary.toLowerCase() };
  }
  const tail = `${String(err?.stderr || '')}\n${String(err?.stdout || '')}`.trim().split(/\r?\n/).slice(-8).join('\n');
  const timedOut = Boolean(err?.killed) || err?.signal === 'SIGTERM' || /timeout after/i.test(String(err?.message || ''));
  const summary = (tail || `${tool} exited${err?.code !== undefined ? ` with code ${err.code}` : ''}${timedOut ? ' (timed out)' : ''}`).slice(0, 800);
  return { summary, raw: `${tail}${timedOut ? '\ntimed out' : ''}${err?.code === 'ENOENT' ? '\nnot installed' : ''}`.toLowerCase() };
}

async function runToolFallbackChain({ ws, task, taskDir, prompt, plan, requestedTool, baseHead, reportOnly, workspaceGrant, runAgent }) {
  if (process.env.PARA_STRATEGIC_REQUEST_ID && (!workspaceGrant || plan.length !== 1 || plan[0] !== 'opencode')) {
    throw new Error('workspace_requires_bound_opencode_task');
  }
  const log = (content, level = 'info') => send(ws, {
    type: 'task_log',
    task_id: task.task_id,
    subtask_id: task.subtask_id,
    content: `[e2e-agent] ${content}`.slice(0, 4000),
    level,
  });
  const mode = toolFallbackMode();
  const requested = requestedTool || '-';
  const attempts = [];
  const signal = taskSignal(task);
  const run = taskRuns.get(executionKey(task));
  let toolError = '';
  log(`tool fallback chain: requested=${requested} plan=${plan.join('>') || '(none installed)'} on=${mode}`);
  if (!plan.length) return { toolError: 'tool fallback chain: no installed tool', toolOutput: '', toolUsed: '' };
  for (let i = 0; i < plan.length; i += 1) {
    if (signal.aborted) { toolError = 'executor_stop_requested'; break; }
    const tool = plan[i];
    if (i > 0 && !reportOnly) {
      try {
        await resetWorkspaceForNextTool(git, taskDir, task, baseHead);
      } catch (resetErr) {
        toolError = `${toolError}; workspace reset before ${tool} failed: ${resetErr instanceof Error ? resetErr.message : String(resetErr)}`;
        log(toolError.slice(0, 1200), 'warn');
        break;
      }
    }
    log(`tool attempt ${i + 1}/${plan.length}: requested=${requested} used=${tool}`);
    let failure = null;
    let safeToFallback = false;
    let output = '';
    try {
      if (run) run.executor = tool;
      if (tool !== 'codex') {
        // Overrides/fallbacks have no Codex close receipt. Conservatively keep
        // their effects unknown; absence of a Codex receipt is not no execution.
        taskExecutionStarted.add(task);
        taskExecutionReceipts.delete(task);
      }
      const result = await runToolOnce(tool, taskDir, prompt, log, reportOnly, workspaceGrant, runAgent,
        signal, result => {
          if (result.executionStarted) taskExecutionStarted.add(task);
          taskExecutionReceipts.set(task, result.receipt);
        });
      if (run) run.executionStarted ||= tool !== 'codex' || result?.executionStarted !== false;
      if (tool === 'codex') {
        output = String(result?.output || '');
        safeToFallback = result?.executionStarted === false;
        if (result?.receipt) taskExecutionReceipts.set(task, result.receipt);
        if (result?.ok !== true || result?.receipt?.status !== 'completed') failure = describeCodexFailure(output);
      } else {
        output = String(result || '');
      }
    } catch (err) {
      failure = describeToolError(tool, err);
      safeToFallback = err?.executionStarted === false || err?.code === 'ENOENT';
    }
    // A real native attempt has already closed here. Preserve its receipt and
    // stop before formatting, another model or publication when cancellation won.
    if (signal.aborted) throw signal.reason;
    if (!failure) {
      signal.throwIfAborted();
      attempts.push(`${tool}:ok`);
      if (output) log(output.slice(0, 4000));
      if (!reportOnly && (tool === 'trae' || tool === 'codex')) await autoFormatPythonFiles(taskDir, ws, task);
      log(`tool chain result: requested=${requested} used=${tool} attempts=${attempts.join(',')}`);
      return { toolError: '', toolOutput: output.trim(), toolUsed: tool };
    }
    // Once any real executor started, effects may exist outside git. Never replay it.
    const fallBack = !signal.aborted && safeToFallback && i < plan.length - 1 && isToolFallbackEligible(failure.raw || failure.summary, mode);
    attempts.push(`${tool}:failed`);
    toolError = `${tool === 'codex' ? codexModelsTriedPrefix(taskDir) : ''}${tool} 失败: ${failure.summary}`;
    log(`tool attempt ${i + 1}/${plan.length} failed: used=${tool} next=${fallBack ? plan[i + 1] : 'stop'} reason=${failure.summary}`, 'warn');
    if (!fallBack) break;
  }
  log(`tool chain result: requested=${requested} used=none attempts=${attempts.join(',')}`, 'warn');
  return { toolError, toolOutput: '', toolUsed: '' };
}

function resolveDeviceToken() {
  const paths = [
    join(homedir(), 'Library/Application Support/com.devfleet.desktop/agent.json'),
    join(homedir(), 'Library/Application Support/com.devfleet.app/agent.json'),
  ];
  for (const path of paths) {
    if (!existsSync(path)) continue;
    try {
      const parsed = JSON.parse(readFileSync(path, 'utf8'));
      if (parsed.deviceToken) return parsed.deviceToken;
    } catch {
      // ignore
    }
  }
  throw new Error('缺少 DEVFLEET_DEVICE_TOKEN，且未找到 agent.json');
}

const git = async (cwd, args, options = {}) => {
  const { stdout, stderr } = await execFileAsync('git', args, {
    cwd,
    maxBuffer: 10 * 1024 * 1024,
    timeout: options.timeout ?? gitCommandTimeoutMs,
    env: {
      ...githubReadEnv(process.env),
      GIT_TERMINAL_PROMPT: '0',
    },
  });
  return (stdout || stderr).trim();
};

async function gitMaybe(cwd, args) {
  try {
    return await git(cwd, args);
  } catch {
    return '';
  }
}

async function postTaskReport(task, { progress = 0, status = 'running', content: rawContent, level = 'info' }) {
  if (taskRuns.get(executionKey(task))?.cancellation && !['running', 'cancelled'].includes(status)) return;
  const receipt = taskExecutionReceipts.get(task);
  const reports = [];
  if (receipt && status !== 'running' && !taskExecutionReceiptsRecorded.has(task)) {
    // Preserve the original candidate/code-identity JSON contract. Native execution
    // evidence is a separate record on the same authenticated, durable task stream.
    reports.push({ status: 'running', progress: Math.min(progress, 99), level,
      content: JSON.stringify({ source: 'codex_exec_jsonl', codex_execution_receipt: receipt }), native: true });
  }
  reports.push({ status, progress, level, content: rawContent || '' });
  for (const report of reports) {
    const content = credentialVault.redact(report.content);
    if (paraReports.record(task, { ...report, content })) {
      await paraReports.drain(); // A missing ACK stays in the outbox; it is not a new execution.
    } else {
      const response = await fetch(`${apiBase}/api/devices/me/task-report`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        signal: AbortSignal.timeout(5000),
        body: JSON.stringify({ task_id: task.task_id, subtask_id: task.subtask_id,
          progress: report.progress, status: report.status, level: report.level,
          content: content.slice(0, 4000) || 'E2E agent 状态更新' }),
      });
      if (!response.ok) {
        const text = await response.text().catch(() => '');
        throw new Error(`task-report failed: ${response.status} ${text.slice(0, 500)}`);
      }
    }
    if (report.native) taskExecutionReceiptsRecorded.add(task);
  }
}

// 任务完成后，把 workspace_path 上报给 Para API，让 merge-worker 能找到工作区入队 merge。
// 受管部署用所有者登录；仅旧环境保留 guest（设备令牌不能申请合并）。
let cachedGuestToken = '';
let cachedGuestTokenAt = 0;
async function getGuestToken() {
  if (cachedGuestToken && Date.now() - cachedGuestTokenAt < 5 * 60 * 1000) return cachedGuestToken;
  if (process.env.DEVFLEET_PARA_CREDENTIALS_FILE) {
    cachedGuestToken = await requestManagedParaSession({
      apiBase, credentialFile: process.env.DEVFLEET_PARA_CREDENTIALS_FILE,
    });
    cachedGuestTokenAt = Date.now();
    return cachedGuestToken;
  }
  const resp = await fetch(`${apiBase}/api/auth/guest`, { method: 'POST' });
  if (!resp.ok) throw new Error(`guest auth failed: ${resp.status}`);
  const body = await resp.json();
  cachedGuestToken = body.token;
  cachedGuestTokenAt = Date.now();
  return cachedGuestToken;
}

async function requestMergeOnComplete(task, taskDir) {
  try {
    const guestToken = await getGuestToken();
    const resp = await fetch(`${apiBase}/api/tasks/${task.task_id}/request-merge`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${guestToken}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        workspace_path: taskDir,
        auto_merge: true,
      }),
    });
    if (!resp.ok) {
      const text = await resp.text().catch(() => '');
      const tag = resp.status === 401 ? 'FAIL-CLOSED Para 鉴权 401（合并入队不可用，见 FHD/docs/autonomy/PARA_MANAGED_CREDENTIALS_401.md）' : 'request-merge failed';
      console.error(`[e2e-agent] ${tag}: ${resp.status} ${text.slice(0, 300)}`);
      return false;
    }
    console.log(`[e2e-agent] request-merge 成功: task=${task.task_id} workspace=${taskDir}`);
    return true;
  } catch (err) {
    console.error('[e2e-agent] request-merge 异常', err);
    return false;
  }
}

const controlReceipts = createReceiptOutbox({
  directory: process.env.XCMAX_CONTROL_RECEIPT_DIR || join(homedir(), 'XCMAX-runtime', 'control-receipts'),
  url: process.env.XCMAX_CONTROL_RECEIPT_URL,
  token: process.env.XCMAX_CONTROL_RECEIPT_TOKEN,
  deviceId: process.env.XCMAX_CONTROL_DEVICE_ID,
});
const paraReports = createParaReportOutbox({
  directory: join(homedir(), 'XCMAX-runtime', 'control-para-reports'),
  url: `${apiBase}/api/devices/me/control-report`, token,
  enabled: process.env.XCMAX_CONTROL_REPORTS_ENABLED === '1',
});
let activeSocket;
const pendingTaskLogs = [];
const send = (ws, rawPayload) => {
  const payload = credentialVault.redactPayload(rawPayload);
  controlReceipts.record(payload);
  if (payload.type === 'task_progress' && paraReports.record(payload, payload)) return;
  const socket = activeSocket?.readyState === WebSocket.OPEN ? activeSocket : ws;
  if (socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify(payload));
  } else if (payload.type === 'task_log') {
    if (pendingTaskLogs.length >= 512) pendingTaskLogs.shift();
    pendingTaskLogs.push(payload);
  }
};

const safeDir = (value) => value.replace(/[^a-zA-Z0-9._-]+/g, '-');

function safeTaskDirName(task) {
  const taskId = String(task?.task_id || Date.now());
  const subtaskId = String(task?.subtask_id || task?.work_branch || 'subtask');
  return safeDir(`${taskId}-${subtaskId}`);
}

async function sourceWorkspaceFromTask(task) {
  const raw = String(task?.workspace_root || task?.source_workspace || '').trim();
  const candidates = [];
  if (raw) candidates.push(raw);
  const envSources = String(process.env.DEVFLEET_SOURCE_WORKSPACE || '')
    .split(':')
    .map((entry) => entry.trim())
    .filter(Boolean);
  candidates.push(...envSources);
  candidates.push('/Users/a4243342/Desktop/XCMAX');

  const description = String(task?.description || '');
  const match = description.match(/管理端来源工作区：([^\r\n]+)/);
  if (match?.[1]) candidates.push(match[1].trim());

  for (const candidate of candidates) {
    if (!candidate || !existsSync(candidate)) continue;
    const root = await gitMaybe(candidate, ['rev-parse', '--show-toplevel']);
    if (root && existsSync(root)) return root;
  }
  return '';
}

function normalizeRepoKey(value) {
  const raw = String(value || '').trim();
  if (!raw) return '';
  let token = raw.replace(/^git@([^:]+):/, 'https://$1/');
  try {
    const parsed = new URL(token);
    token = `${parsed.hostname}${parsed.pathname}`;
  } catch {
    token = token.replace(/^https?:\/\//, '').replace(/^ssh:\/\//, '');
  }
  return token
    .replace(/\.git$/i, '')
    .replace(/\/+$/g, '')
    .toLowerCase();
}

async function sourceWorkspaceMatchesRepo(sourceWorkspace, repoUrl) {
  if (!sourceWorkspace) return false;
  if (!repoUrl) return true;
  const wanted = normalizeRepoKey(repoUrl);
  if (!wanted) return true;
  const remotes = await gitMaybe(sourceWorkspace, ['remote', '-v']);
  if (remotes.split(/\r?\n/).some((line) => normalizeRepoKey(line.split(/\s+/)[1] || '').includes(wanted))) {
    return true;
  }
  return wanted.includes('github.com/42433422/xcmax')
    && sourceWorkspace.replace(/\\/g, '/').endsWith('/XCMAX');
}

async function refreshBaseBranchFromOrigin(taskDir, repoUrl, baseBranch) {
  const remoteRef = `refs/remotes/origin/${baseBranch}`;
  await git(taskDir, ['remote', 'set-url', 'origin', repoUrl]);
  await git(taskDir, ['remote', 'set-url', '--push', 'origin', repoUrl]);
  await git(taskDir, [
    'fetch',
    '--no-tags',
    'origin',
    `+refs/heads/${baseBranch}:${remoteRef}`,
  ]);
  const remoteHead = await git(taskDir, [
    'rev-parse',
    '--verify',
    `${remoteRef}^{commit}`,
  ]);
  await git(taskDir, ['checkout', '-B', baseBranch, remoteHead]);
  const localHead = await git(taskDir, ['rev-parse', '--verify', 'HEAD']);
  if (localHead !== remoteHead) {
    throw new Error(
      `base refresh mismatch branch=${baseBranch} local=${localHead} remote=${remoteHead}`,
    );
  }
  console.log(`[e2e-agent] 基线已刷新 ${baseBranch}@${remoteHead.slice(0, 12)}`);
  return remoteHead;
}

async function cloneSourceWorkspace(sourceWorkspace, taskDir, task, root) {
  // 先尝试从本地 sourceWorkspace clone（快，避免 GitHub 网络延迟）。
  // 如果 sourceWorkspace 太大或 clone 失败，fallback 到 GitHub repoUrl（带代理）。
  const repoUrl = String(task?.repo_url || '').trim();
  const baseBranch = String(task?.base_branch || 'main').trim() || 'main';
  try {
    await git(process.cwd(), ['clone', '--shared', sourceWorkspace, taskDir]);
  } catch (cloneErr) {
    console.error(`[e2e-agent] clone sourceWorkspace 失败 (${String(cloneErr).slice(0, 200)})，尝试从 GitHub clone`);
    if (!repoUrl) throw cloneErr;
    if (!removeOwnWorkspace(taskDir, root)) throw cloneErr; // 失败 clone 可能留下半成品（如磁盘满），只删本任务目录
    // 从 GitHub clone，用 --depth 1 避免 clone 全部历史
    await git(process.cwd(), ['clone', '--depth', '1', '--single-branch', '--branch', baseBranch, repoUrl, taskDir]);
    // clone 成功后 origin 已经指向 GitHub，不需要再 set-url
    if (task.work_branch) await gitMaybe(taskDir, ['checkout', '-B', task.work_branch]);
    return;
  }
  if (repoUrl) {
    // sourceWorkspace 是本地路径，clone 后 origin 指向它。
    // 必须 fail-closed 地刷新并核对远程基线。不能用 fetch 输出或 loose-ref
    // 文件是否存在判断成功：成功 fetch 可以没有 stdout，remote ref 也可能
    // 只存在于 packed-refs；旧逻辑会因此悄悄从陈旧本地 main 创建工作分支。
    await refreshBaseBranchFromOrigin(taskDir, repoUrl, baseBranch);
  } else if (task.base_branch) {
    if (!(await gitMaybe(taskDir, ['checkout', task.base_branch]))) {
      await gitMaybe(taskDir, ['checkout', '-B', task.base_branch, `origin/${task.base_branch}`]);
    }
  }
  await git(taskDir, ['checkout', '-B', task.work_branch]);
}

function excludeAgentMetadata(taskDir) {
  const excludePath = join(taskDir, '.git', 'info', 'exclude');
  if (!existsSync(excludePath)) return;
  const current = readFileSync(excludePath, 'utf8');
  const existing = new Set(current.split(/\r?\n/).map((line) => line.trim()));
  const missing = ['.devfleet/', '.trae/'].filter((entry) => !existing.has(entry));
  if (!missing.length) return;
  writeFileSync(
    excludePath,
    `${current}${current.endsWith('\n') || !current ? '' : '\n'}${missing.join('\n')}\n`,
  );
}

function isReportOnlyTask(task) {
  // The server-generated ticket title carries the authorized mode.  Customer
  // reproduction and role handoffs in the description cannot override it.
  if (/^\[xcmax:[a-f0-9]{32}:[a-f0-9]{32}\] \[(?:dot|codex|opencode):report_only\](?:\s|$)/i.test(String(task?.title || ''))) return true;
  const text = `${task?.title || ''}\n${task?.description || ''}`.toLowerCase();
  const explicit = [...text.matchAll(/(?:modstore_)?report_only\s*[:=]\s*(0|1|true|false)/g)];
  if (explicit.length) {
    const value = explicit.at(-1)[1];
    return value === '1' || value === 'true';
  }
  return text.includes('modstore_report_only=1')
    || text.includes('report_only=true')
    || text.includes('[report-only]')
    || text.includes('report-only mode')
    || text.includes('只读')
    || text.includes('不要修改')
    || text.includes('不修改任何文件');
}

function reportOnlyTargetBranch(task) {
  if (!isReportOnlyTask(task)) return '';
  const texts = [
    String(task?.description || ''),
    String(task?.title || ''),
  ];
  for (const text of texts) {
    const match = text.match(/target branch (?:to inspect|to verify)\s*:\s*`([^`\r\n]+)`/i)
      || text.match(/\bTARGET_BRANCH=([^\s\r\n]+)/i);
    const branch = (match?.[1] || '').trim();
    if (!branch || branch.startsWith('-') || branch.includes('..') || /[\s~^:?*[\\]/.test(branch)) {
      continue;
    }
    return branch;
  }
  return '';
}

async function prepareReportOnlyTargetBranch(taskDir, task) {
  const targetBranch = reportOnlyTargetBranch(task);
  if (!targetBranch) return null;
  const baseBranch = (task?.base_branch || 'main').trim() || 'main';
  const baseRef = `refs/remotes/origin/${baseBranch}`;
  const targetRef = `refs/remotes/origin/${targetBranch}`;
  await git(taskDir, [
    'fetch',
    '--no-tags',
    'origin',
    `+refs/heads/${baseBranch}:${baseRef}`,
  ]);
  let targetSource = 'origin';
  if (targetBranch !== baseBranch) {
    try {
      await git(taskDir, [
        'fetch',
        '--no-tags',
        'origin',
        `+refs/heads/${targetBranch}:${targetRef}`,
      ]);
    } catch (originError) {
      if (!existsSync(bareRepo)) throw originError;
      await git(taskDir, [
        'fetch',
        '--no-tags',
        bareRepo,
        `+refs/heads/${targetBranch}:${targetRef}`,
      ]);
      targetSource = 'bareRepo';
    }
  }
  await git(taskDir, ['cat-file', '-e', `${baseRef}^{commit}`]);
  await git(taskDir, ['cat-file', '-e', `${targetRef}^{commit}`]);
  const baseSha = await git(taskDir, ['rev-parse', '--verify', `${baseRef}^{commit}`]);
  const targetSha = await git(taskDir, ['rev-parse', '--verify', `${targetRef}^{commit}`]);
  const evidence = {
    verified_at: new Date().toISOString(),
    base_branch: baseBranch,
    base_ref: baseRef,
    base_sha: baseSha,
    target_branch: targetBranch,
    target_ref: targetRef,
    target_sha: targetSha,
    target_source: targetSource,
  };
  console.log(
    `[e2e-agent] report-only refs verified base=${baseSha.slice(0, 12)} target=${targetSha.slice(0, 12)} source=${targetSource}`,
  );
  return evidence;
}

function reportOnlyRefEvidencePrompt(evidence) {
  if (!evidence) return '';
  return [
    '',
    'E2E_REPORT_ONLY_REF_EVIDENCE_JSON:',
    JSON.stringify(evidence),
    'The e2e-agent fetched and verified both refs with git cat-file immediately before invoking you.',
    reportOnlyPatchInstruction,
    'Use the exact base_ref and target_ref above. If a lookup disagrees, retry the exact refs once before reporting target_branch_unavailable.',
  ].join('\n');
}

function buildReportOnlyContent(task, output) {
  const body = String(output || '').trim();
  return [
    '[e2e-agent] report-only task completed',
    `task_id=${task.task_id}`,
    `subtask_id=${task.subtask_id}`,
    '',
    body || '执行器已正常返回，但没有产生额外文本输出。',
  ].join('\n').slice(0, 4000);
}

const defaultCapabilities = () => ({
  node_version: process.version,
  docker: false,
  gpu: false,
  e2e_agent: true,
});

async function prepareWorkspace(task) {
  // A hosted fix starts from the immutable commit authorized by management.
  if (candidateMode()) {
    const base = candidateBaseSha();
    if (process.env.PARA_GITHUB_SOURCE_SHA && task.base_branch !== base) {
      throw new Error('original_pr_commit_mismatch');
    }
    task = { ...task, base_branch: base };
  }
  const repoUrl = (task.repo_url || '').trim();
  const root = paraReports.handles(task) ? join(homedir(), 'XCMAX-runtime', 'control-workspaces') : workspaceRoot;
  const taskDir = join(root, safeTaskDirName(task));
  mkdirSync(root, { recursive: true });
  if (existsSync(taskDir)) throw new Error('workspace_reconciliation_required: ' + taskDir);
  return withFailureCleanup(taskDir, async () => {
    if (/^[0-9a-f]{40}$/.test(task.base_branch || '')) {
      await git(process.cwd(), ['clone', '--no-checkout', '--filter=blob:none', repoUrl, taskDir]);
      await git(taskDir, ['fetch', '--depth', '1', 'origin', task.base_branch]);
      await git(taskDir, ['checkout', '--detach', task.base_branch]);
      if (await git(taskDir, ['rev-parse', 'HEAD']) !== task.base_branch) throw new Error('handoff_commit_mismatch');
      await git(taskDir, ['checkout', '-b', task.work_branch]);
      return taskDir;
    }
    const sourceWorkspace = await sourceWorkspaceFromTask(task);

    if (sourceWorkspace && await sourceWorkspaceMatchesRepo(sourceWorkspace, repoUrl)) {
      await cloneSourceWorkspace(sourceWorkspace, taskDir, task, root);
      return taskDir;
    }

    if (!repoUrl) {
      mkdirSync(taskDir, { recursive: true });
      if (!existsSync(join(taskDir, '.git'))) await git(taskDir, ['init', '-b', task.base_branch || 'main']);
      try {
        await git(taskDir, ['checkout', task.work_branch]);
      } catch {
        await git(taskDir, ['checkout', '-b', task.work_branch]);
      }
      return taskDir;
    }

    await git(process.cwd(), ['clone', '--branch', task.base_branch || 'main', '--single-branch', repoUrl, taskDir]);
    await git(taskDir, ['checkout', '-b', task.work_branch]);
    return taskDir;
  }, cleanupWorkspace);
}

const WORKSPACE_RETENTION_MS = (() => {
  const raw = process.env.DEVFLEET_WORKSPACE_RETENTION_MS?.trim();
  const parsed = raw ? Number.parseInt(raw, 10) : NaN;
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : 2 * 60 * 60 * 1000;
})();

// 任务终态后回收 per-task 克隆：分支已 push 到 origin/bareRepo，本地克隆可弃。
// 仅删 workspaceRoot 下的任务子目录，绝不删共享根（无 repoUrl 时 taskDir === workspaceRoot）。
function cleanupWorkspace(taskDir) {
  try {
    if (existsSync(taskDir) && removeOwnWorkspace(taskDir, workspaceRoot)) console.log(`[e2e-agent] 已回收工作区 ${taskDir}`);
  } catch (err) {
    console.error('[e2e-agent] 工作区回收失败', err);
  }
}

// 启动时清理崩溃遗留的陈旧任务工作区，防止 workspace 无限膨胀。
function gcStaleWorkspaces() {
  try {
    if (!existsSync(workspaceRoot)) return;
    const now = Date.now();
    for (const name of readdirSync(workspaceRoot)) {
      if (!/^[0-9a-f]{8}-[0-9a-f]{4}-/i.test(name)) continue; // 仅任务 UUID 目录
      const dir = join(workspaceRoot, name);
      try {
        const st = statSync(dir);
        if (st.isDirectory() && !existsSync(join(dir, '.devfleet'))
            && now - st.mtimeMs > WORKSPACE_RETENTION_MS) {
          rmSync(dir, { recursive: true, force: true });
          console.log(`[e2e-agent] GC 清理陈旧工作区 ${dir}`);
        }
      } catch {}
    }
  } catch (err) {
    console.error('[e2e-agent] 工作区 GC 失败', err);
  }
}

// 工具(如 trae)可能按 prompt 指示自行 commit —— 此时工作区干净，
// 仅靠 git status 永远检测不到。HEAD 相对任务基线移动也算有效变更。
async function headMovedFromBase(taskDir, baseHead) {
  const head = (await gitMaybe(taskDir, ['rev-parse', '--verify', 'HEAD'])).trim();
  if (!head) return false;
  return head !== baseHead;
}

async function waitForMeaningfulChanges(taskDir, timeoutMs = 900_000, baseHead = '', signal) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    signal?.throwIfAborted();
    const dirty = await git(taskDir, [
      'status', '--porcelain', '--', '.',
    ]);
    if (dirty) return true;
    if (baseHead !== undefined && await headMovedFromBase(taskDir, baseHead)) return true;
    await new Promise((resolve) => setTimeout(resolve, 3000));
  }
  return false;
}

function publicationDestination(value, cwd) {
  let url = String(value || '').trim();
  const github = parseGithubRepoFull(url);
  if (github) return { url, key: `github:${github.toLowerCase()}` };
  if (/^file:/i.test(url)) url = fileURLToPath(url);
  if (isAbsolute(url) || !/^[^/]+:/.test(url)) url = realpathSync(resolve(cwd, url));
  return { url, key: url };
}

async function pushBranch(taskDir, branch, repoUrl = '') {
  const declaredTarget = String(repoUrl || '').trim();
  let commitSha = '';
  try {
    commitSha = (await git(taskDir, ['rev-parse', '--verify', 'HEAD^{commit}'])).trim();
    if (!/^[0-9a-f]{40}$/.test(commitSha)) throw new Error('publication_candidate_missing');
  } catch {
    console.error('[e2e-agent] publication_candidate_unconfirmed');
    return { pushed: false, commit_sha: '' };
  }
  const publication = { pushed: false, commit_sha: commitSha, target: '' };
  const publish = async remote => {
    const ref = `refs/heads/${branch}`;
    await git(taskDir, ['push', remote, `${commitSha}:${ref}`]);
    if ((await git(taskDir, ['ls-remote', '--heads', remote, ref])).trim() !== `${commitSha}\t${ref}`) {
      throw new Error('publication_remote_head_mismatch');
    }
  };
  try {
    let target = 'origin';
    if (declaredTarget) {
      const expected = publicationDestination(declaredTarget, process.cwd());
      const urls = (await git(taskDir, ['remote', 'get-url', '--push', '--all', 'origin'])).trim().split(/\r?\n/);
      if (urls.length !== 1 || !urls[0]) throw new Error('publication_origin_changed');
      if (publicationDestination(urls[0], taskDir).key !== expected.key) {
        const oldRepo = parseGithubRepoFull(declaredTarget), currentRepo = parseGithubRepoFull(urls[0]);
        if (!oldRepo || !currentRepo) throw new Error('publication_origin_changed');
        const execGh = async args => (await execFileAsync('gh', args, { cwd: taskDir, timeout: 60_000 })).stdout;
        const oldIdentity = await readGithubRepositoryIdentity(oldRepo, execGh);
        const currentIdentity = await readGithubRepositoryIdentity(currentRepo, execGh);
        if (oldIdentity.repository_id !== currentIdentity.repository_id
            || oldIdentity.repository !== currentIdentity.repository) throw new Error('publication_origin_changed');
      }
      target = expected.url;
    }
    await publish(target);
    return { ...publication, pushed: true, target: declaredTarget ? 'declared_repository' : 'origin' };
  } catch {
    console.log('[e2e-agent] publication_unconfirmed，将保存本地恢复副本');
  }
  try {
    if (!existsSync(bareRepo)) {
      mkdirSync(bareRepo, { recursive: true });
      await execFileAsync('git', ['init', '--bare', bareRepo]);
    }
    await publish(publicationDestination(bareRepo, process.cwd()).url);
    console.log(`[e2e-agent] 本地恢复副本已保存 ${branch}；指定仓库发布状态不会因此改变`);
    return { ...publication, pushed: !declaredTarget, target: 'local_recovery' };
  } catch {
    // 无可用远端（origin 与 bareRepo 都不可推）：本地已 commit，
    // 结果通过 task_log 回传，不让整个任务因推送失败而崩。
    console.error('[e2e-agent] publication_recovery_unconfirmed，原提交仍保留在工作区');
    return publication;
  }
}

// trae-cli 写完代码后自动格式化 .py 文件，避免 Black formatter CI 失败。
// 扫描 git diff 找出修改过的 .py 文件，对它们跑 black/ruff format。
// 如果 black/ruff 不可用，跳过（不阻塞任务）。
async function autoFormatPythonFiles(taskDir, ws, task) {
  try {
    // 找出本次工作区修改/新增的 .py 文件
    const status = await gitMaybe(taskDir, ['status', '--porcelain']);
    if (!status) return;
    const pyFiles = status
      .split(/\r?\n/)
      .map((line) => line.slice(3).trim().split(/\s+/)[0])
      .filter((file) => file && file.endsWith('.py'))
      .filter((file) => !file.startsWith('.git/'))
      .slice(0, 50);
    if (pyFiles.length === 0) return;

    // 优先用 ruff format（XCMAX 工作区规则：格式化唯一工具是 Ruff）
    // 回退到 black（如果 ruff 不可用）
    const formatters = [
      { cmd: 'ruff', args: ['format', ...pyFiles] },
      { cmd: 'python3', args: ['-m', 'ruff', 'format', ...pyFiles] },
      { cmd: 'black', args: pyFiles },
      { cmd: 'python3', args: ['-m', 'black', ...pyFiles] },
    ];
    let formatted = false;
    let lastError = '';
    for (const { cmd, args } of formatters) {
      try {
        await execFileAsync(cmd, args, {
          cwd: taskDir,
          env: toolEnv('', 'formatter'),
          maxBuffer: 5 * 1024 * 1024,
          timeout: 30_000,
        });
        formatted = true;
        send(ws, {
          type: 'task_log',
          task_id: task.task_id,
          subtask_id: task.subtask_id,
          content: `[e2e-agent] 自动格式化 ${pyFiles.length} 个 .py 文件 (via ${cmd})`,
          level: 'info',
        });
        break;
      } catch (err) {
        lastError = String(err?.message || err).slice(0, 200);
        // 试下一个 formatter
      }
    }
    if (!formatted) {
      // 不阻塞任务，只记日志
      send(ws, {
        type: 'task_log',
        task_id: task.task_id,
        subtask_id: task.subtask_id,
        content: `[e2e-agent] 自动格式化跳过：ruff/black 不可用或全部失败 (${lastError})`,
        level: 'warn',
      });
    }
  } catch (err) {
    // 格式化失败不阻塞任务，CI 失败时再人工修复
    console.error('[e2e-agent] autoFormatPythonFiles error', err);
  }
}

async function finalizeTask(ws, task, taskDir, baseHead = '') {
  taskSignal(task).throwIfAborted();
  const status = await gitMaybe(taskDir, ['status', '--porcelain']);
  if (!status || !status.trim()) {
    // 工作区干净但 HEAD 已移动：工具(如 trae)已自行 commit → 跳过空 commit，直接 push。
    if (await headMovedFromBase(taskDir, baseHead)) {
      await checkTaskControl(task);
      if (candidateMode()) return settleCandidate(ws, task, taskDir, baseHead);
      const pushedCommitted = await pushBranch(taskDir, task.work_branch, task.repo_url);
      return settleAfterPush(ws, task, taskDir, baseHead, pushedCommitted,
        pushedCommitted.pushed
          ? '[e2e-agent] 工具已自行 commit，分支已 push'
          : '[e2e-agent] 工具已自行 commit（无可用远端，结果见日志/本地分支）');
    }
    send(ws, {
      type: 'task_log',
      task_id: task.task_id,
      subtask_id: task.subtask_id,
      content: '[e2e-agent] finalizeTask: git status 空，无文件改动可提交',
      level: 'info',
    });
    return false;
  }
  await git(taskDir, ['config', 'user.name', 'DevFleet E2E Agent']);
  await git(taskDir, ['config', 'user.email', 'e2e@devfleet.local']);
  await git(taskDir, ['add', '-A', '--', '.']);
  await git(taskDir, ['commit', '-m', `devfleet: ${task.title}`]);
  await checkTaskControl(task);
  if (candidateMode()) return settleCandidate(ws, task, taskDir, baseHead);
  const pushed = await pushBranch(taskDir, task.work_branch, task.repo_url);
  return settleAfterPush(ws, task, taskDir, baseHead, pushed,
    pushed.pushed
      ? 'E2E agent 已完成 commit 与 push'
      : 'E2E agent 已完成 commit（无可用远端，结果见日志/本地分支）');
}

async function settleCandidate(ws, task, taskDir, baseHead) {
  requireWorkspaceCandidate(task, workspaceTaskGrants.get(task));
  const receipt = await exportCandidate(task, taskDir, baseHead);
  await postTaskReport(task, { status: 'completed', progress: 100, content: JSON.stringify(receipt) });
  send(ws, { type: 'task_progress', task_id: task.task_id, subtask_id: task.subtask_id,
    progress: 100, status: 'completed' });
  return true; // Only the Para code task ended. Management still requires publication and verification.
}

// 交付管道硬门：push 后由设备代理（系统侧）开 hold-merge PR，不依赖 Codex/Cursor 自觉。
// 该开却开不出 → fail-closed（任务 failed，分支保留），禁止静默 completed。
async function settleAfterPush(ws, task, taskDir, baseHead, publication, okLog) {
  taskSignal(task).throwIfAborted();
  if (publication?.pushed !== true || !/^[0-9a-f]{40}$/.test(publication.commit_sha || '')) {
    await failTask(ws, task, 'publication_not_verified: 原提交仍保留在工作区，未报告完成。');
    return false;
  }
  const pr = await openPullRequestAfterPush(ws, task, taskDir, publication.commit_sha);
  const gate = requirePrUrlAfterPush(task, pr, process.env, publication.commit_sha);
  if (!gate.ok) {
    await failTask(ws, task, `[e2e-agent] FAIL-CLOSED ${gate.reason}`);
    return false;
  }
  try {
    await reportCodeIdentity(task, taskDir, baseHead, publication, pr);
  } catch (err) {
    await failTask(ws, task, `publication_identity_unconfirmed: ${String(err).slice(0, 300)}`);
    return false;
  }
  send(ws, {
    type: 'task_progress',
    task_id: task.task_id,
    subtask_id: task.subtask_id,
    progress: 100,
    status: 'completed',
  });
  send(ws, {
    type: 'task_log',
    task_id: task.task_id,
    subtask_id: task.subtask_id,
    content: okLog,
    level: 'info',
  });
  if (task.auto_merge === true) {
    await requestMergeOnComplete(task, taskDir);
  }
  return true;
}

async function openPullRequestAfterPush(ws, task, taskDir, expectedHead) {
  const decision = shouldOpenPrForPushedTask(task);
  const log = (content, level) => send(ws, { type: 'task_log', task_id: task.task_id,
    subtask_id: task.subtask_id, content, level });
  if (!decision.open) {
    if (decision.reason !== 'auto_merge_handled_by_merge_worker') log(`[e2e-agent] 未开 PR：${decision.reason}`, 'warn');
    return null;
  }
  try {
    const execGh = async (args) => (await execFileAsync('gh', args, {
      cwd: taskDir, maxBuffer: 10 * 1024 * 1024, timeout: 60_000 })).stdout;
    const pr = await ensurePullRequestForPushedBranch(buildPushedPrRequest(task, process.env, expectedHead), execGh);
    log(`[e2e-agent] ${pr.created ? '已开 PR' : '复用已有 PR'}（hold-merge，未开 auto-merge）：${pr.url}`, 'info');
    return pr;
  } catch (err) {
    log(`[e2e-agent] push 成功但开 PR 失败（分支已保留）：${describePushedPrFailure(err)}`, 'error');
    return null;
  }
}

async function reportCodeIdentity(task, taskDir, baseHead, publication, pr = null) {
  await postTaskReport(task, { status: 'completed', progress: 100,
    content: JSON.stringify({ ...await sourceIdentity(taskDir, publication.commit_sha), base_sha: baseHead,
      branch: task.work_branch, pr_url: pr?.url || null, repository_id: pr?.repository_id,
      repository: pr?.repository,
      pushed: publication.pushed, publication_target: publication.target,
      workspace_preserved: true, delivery: 'requires_mainline_and_customer_acceptance' }) });
}

async function failTask(ws, task, content) {
  if (taskRuns.get(executionKey(task))?.cancellation) return;
  const message = String(content || 'E2E agent 执行失败').slice(0, 4000);
  send(ws, {
    type: 'task_log',
    task_id: task.task_id,
    subtask_id: task.subtask_id,
    content: message,
    level: 'error',
  });
  try {
    await postTaskReport(task, {
      progress: 0,
      status: 'failed',
      content: message,
      level: 'error',
    });
  } catch (err) {
    console.error('[e2e-agent] task-report failed', err);
  }
  send(ws, {
    type: 'task_progress',
    task_id: task.task_id,
    subtask_id: task.subtask_id,
    progress: 0,
    status: 'failed',
  });

}

async function checkTaskControl(task) {
  await controlReceipts.check(task);
  taskSignal(task).throwIfAborted();
}

async function reportCancellation(ws, task) {
  const control = controlReceipts.cancellation(task);
  const native = taskExecutionReceipts.get(task);
  const notStarted = !taskExecutionStarted.has(task);
  const exited = native?.reason === 'codex_cancelled'
    && ['posix_process_group', 'windows_taskkill_tree'].includes(native.termination_method);
  const finished = native?.status === 'completed' && native.exit_code === 0;
  // Only the native adapter's awaited close, or never launching a native call,
  // proves stop. An aborted signal alone cannot acknowledge an executor stop.
  if (control && (notStarted || exited || finished)) {
    controlReceipts.record({ type: 'task_progress', task_id: task.task_id, subtask_id: task.subtask_id,
      status: 'cancelled', progress: 0, cancellation: {
        intent_id: control.intent_id, outcome: notStarted ? 'not_started' : 'process_exited',
        usage_status: notStarted ? 'not_started' : finished ? 'known' : 'unknown', native: notStarted ? null : native,
      } });
    await controlReceipts.drain();
  }
  await failTask(ws, task, JSON.stringify({ source: 'mac_control_cancel', control,
    stop_confirmed: Boolean(exited || notStarted || finished), model_usage_settled: false,
    workspace_preserved: true }));
}

export async function handleTask(ws, task, { runAgent = runOpenCodeAgent, isAvailable = toolAvailable } = {}) {
  let taskDir = null;
  let workspaceGrant;
  let completed = false;
  const local = controlReceipts.signal(task);
  const original = taskRuns.get(executionKey(task))?.signal || agentShutdown.signal;
  taskSignals.set(task, local ? AbortSignal.any([original, local]) : original);
  try {
  await checkTaskControl(task);
  // Budget refusal precedes workspace fetches, credential grants and model probes.
  const reportOnly = isReportOnlyTask(task);
  const targetBranch = reportOnlyTargetBranch(task);
  const baseBranch = (task?.base_branch || 'main').trim() || 'main';
  const reservedEvidence = targetBranch ? reportOnlyRefEvidencePrompt({
    verified_at: '9999-12-31T23:59:59.999Z', base_branch: baseBranch,
    base_ref: `refs/remotes/origin/${baseBranch}`, base_sha: '0'.repeat(64),
    target_branch: targetBranch, target_ref: `refs/remotes/origin/${targetBranch}`,
    target_sha: '0'.repeat(64), target_source: 'bareRepo',
  }) : '';
  try {
    const receipt = checkIncidentExecutionBudget(task.description, {
      reservedChars: reservedEvidence ? [...reservedEvidence].length + 2 : 0,
    });
    if (receipt) taskOutputLog(ws, task)(
      `incident_execution_budget_receipt=${JSON.stringify({ ...receipt, status: 'validated' })}`,
    );
  } catch (error) {
    await failTask(ws, task, `${error.message}; incident_execution_budget_receipt=${JSON.stringify(
      error.budgetReceipt || { status: 'rejected', output_limit_enforced: false },
    )}`);
    return;
  }
  send(ws, {
    type: 'task_progress',
    task_id: task.task_id,
    subtask_id: task.subtask_id,
    progress: 10,
    status: 'running',
  });
  workspaceGrant = await bindWorkspaceTask(task);
  if (workspaceGrant) {
    if ((workspaceGrant.role === 'fix') === reportOnly) throw new Error('workspace_role_mode_mismatch');
    workspaceTaskGrants.set(task, workspaceGrant);
  }
  taskDir = await prepareWorkspace(task);
  taskSignal(task).throwIfAborted();
  const reportOnlyRefEvidence = reportOnly
    ? await prepareReportOnlyTargetBranch(taskDir, task)
    : null;
  mkdirSync(join(taskDir, '.devfleet'), { recursive: true });
  if (reportOnlyRefEvidence) {
    await writeReportOnlyPatch(taskDir, reportOnlyRefEvidence, gitCommandTimeoutMs);
    await writeTaskMetadata(
      taskDir, 'REPORT_ONLY_REFS.json',
      `${JSON.stringify(reportOnlyRefEvidence, null, 2)}\n`,
    );
  }
  const executionPrompt = insertBeforeLoopContext(
    task.description, reportOnlyRefEvidencePrompt(reportOnlyRefEvidence),
  );
  checkIncidentExecutionBudget(executionPrompt);
  await writeTaskMetadata(
    taskDir, 'TASK.md',
    `# DevFleet 任务\n\n## 标题\n${task.title}\n\n## 要求\n${executionPrompt}\n\n## 工作分支\n${task.work_branch}\n`,
  );
  excludeAgentMetadata(taskDir);
  // 任务基线 HEAD：工具自行 commit 时靠它识别变更（工作区会是干净的）。
  // 新仓库无提交时为空串，之后任何 HEAD 出现即视为变更。
  const baseHead = (await gitMaybe(taskDir, ['rev-parse', '--verify', 'HEAD'])).trim();
  send(ws, {
    type: 'task_log',
    task_id: task.task_id,
    subtask_id: task.subtask_id,
    content: `[e2e-agent] 工作区就绪: ${taskDir}`,
    level: 'info',
  });
  send(ws, {
    type: 'task_progress',
    task_id: task.task_id,
    subtask_id: task.subtask_id,
    progress: 40,
    status: 'running',
  });

  const agentConfig = resolveAgentConfig();
  const requestedTool = requestedToolName(task, agentConfig);
  const devTool = effectiveToolName({ task, agentConfig });
  let plan = toolAttemptPlan({ task, agentConfig, isAvailable });
  if (!plan) {
    plan = isAvailable(devTool) ? [devTool] : [];
    if (!forcedToolName() && plan.length) {
      if (devTool === 'codex' && process.env.DEVFLEET_CODEX_TRAE_FAILOVER !== '0' && traeAgentAvailable()) plan.push('trae');
      if (devTool === 'trae' && process.env.DEVFLEET_TRAE_CODEX_FAILOVER !== '0' && codexAgentAvailable()) plan.push('codex');
    }
  }
  if (requestedTool && requestedTool !== devTool) {
    taskOutputLog(ws, task)(`tool override: requested=${requestedTool} effective=${devTool}`);
  }
  let toolError = '';
  let toolOutput = '';
  const hasExecutor = plan.length > 0;
  await checkTaskControl(task);
  if (hasExecutor) {
    ({ toolError, toolOutput } = await runToolFallbackChain({
      ws,
      task,
      taskDir,
      prompt: executionPrompt,
      plan,
      requestedTool,
      baseHead,
      reportOnly,
      workspaceGrant,
      runAgent,
    }));
  } else if (requestedTool || devTool || reportOnly) {
    toolError = 'requested_executor_unavailable';
  }
  // A dirty workspace or a model's answer never overrides an executor failure.
  taskSignal(task).throwIfAborted();
  if (toolError) {
    await failTask(ws, task, `[e2e-agent] ${toolError}; workspace_preserved=${taskDir}`);
    return;
  }

  if (reportOnly) {
    const content = buildReportOnlyContent(task, toolOutput);
    send(ws, {
      type: 'task_log',
      task_id: task.task_id,
      subtask_id: task.subtask_id,
      content,
      level: 'info',
    });
    try {
      await postTaskReport(task, {
        progress: 100,
        status: 'completed',
        content,
        level: 'info',
      });
      completed = true;
      send(ws, { type: 'task_progress', task_id: task.task_id, subtask_id: task.subtask_id,
        progress: 100, status: 'completed' });
    } catch (err) {
      await failTask(
        ws,
        task,
        `[e2e-agent] report-only 完成回写失败: ${err instanceof Error ? err.message : String(err)}`,
      );
    }
    return;
  }

  const waitMs = hasExecutor ? 120_000 : 900_000;
  if (!(await waitForMeaningfulChanges(taskDir, waitMs, baseHead, taskSignal(task)))) {
    await failTask(
      ws,
      task,
      toolError
        ? `[e2e-agent] ${toolError}; ${waitMs}ms 内未检测到有效代码变更`
        : `[e2e-agent] ${waitMs}ms 内未检测到有效代码变更`,
    );
    return;
  }

  send(ws, {
    type: 'task_progress',
    task_id: task.task_id,
    subtask_id: task.subtask_id,
    progress: 80,
    status: 'running',
  });
  await checkTaskControl(task);
  completed = await finalizeTask(ws, task, taskDir, baseHead);
  } catch (error) {
    if (!controlReceipts.cancellation(task)) throw error;
    await reportCancellation(ws, task);
  } finally {
    // Failed/unknown work remains available for reconciliation; only delivered work is disposable.
    codexModelAttemptsByTaskDir.delete(taskDir);
    if (completed && !paraReports.handles(task)) cleanupWorkspace(taskDir);
    workspaceTaskGrants.delete(task);
    controlReceipts.finish(task);
    taskSignals.delete(task);
    if (workspaceGrant) await workspaceGrant.close();
  }
}

const taskQueuesByTool = new Map(supportedToolNames.map((tool) => [tool, []]));
const runningTools = new Set();
const runningTaskPromises = new Set();
const runningTaskIdsByTool = new Map();
const knownSubtasks = new Set();

function taskToolName(task) {
  return effectiveToolName({ task, fallback: 'codex' });
}

function acceptTask(ws, task) {
  // An overlapping execute frame must not rebind the active report stream to a
  // different attempt before enqueueTask rejects the duplicate subtask.
  if (knownSubtasks.has(String(task?.subtask_id || '').trim())) return false;
  controlReceipts.bind(task);
  paraReports.bind(task);
  return enqueueTask(ws, task);
}

function enqueueTask(ws, task) {
  if (agentShutdown.signal.aborted) return false;
  if (process.env.GITHUB_ACTIONS === 'true') {
    const request = process.env.PARA_GITHUB_REQUEST_ID;
    const marker = request && `[xcmax:${createHash('sha256').update(request).digest('hex').slice(0, 32)}:`;
    if (!marker || !String(task?.title || '').startsWith(marker)) {
      console.error('[e2e-agent] rejected task outside this GitHub dispatch');
      return false;
    }
    if (process.env.PARA_GITHUB_STAGE === 'resume' && !isReportOnlyTask(task)) {
      void failTask(ws, task, 'isolated_resume_requires_read_only_verification');
      return false;
    }
  }
  const assignedTool = requestedToolName(task);
  if (pausedByOpenCodePolicy(assignedTool)) {
    void failTask(ws, task, assignedTool + ' 已暂停派工，请使用 OpenCode');
    return false;
  }
  const subtaskId = String(task?.subtask_id || '').trim();
  if (subtaskId && knownSubtasks.has(subtaskId)) return false;
  if (subtaskId) knownSubtasks.add(subtaskId);
  const controller = new AbortController();
  const key = executionKey(task);
  taskRuns.set(key, { task, controller, signal: AbortSignal.any([agentShutdown.signal, controller.signal]),
    executionStarted: false, executor: '', cancellation: null });
  const cancellation = pendingCancellations.get(key) || task.cancellation;
  if (cancellation) requestTaskCancellation(cancellation);
  pendingCancellations.delete(key);
  const tool = taskToolName(task);
  enqueueByPriority(taskQueuesByTool.get(tool), { ws, task, tool });
  publishToolStatus(ws);
  drainToolQueue(tool);
  return true;
}

async function recoverPendingTask(ws) {
  if (agentShutdown.signal.aborted) return;
  if (ws.readyState !== WebSocket.OPEN) return;
  try {
    await paraReports.drain();
    const response = await fetch(`${apiBase}/api/devices/me/pending-task`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!response.ok) throw new Error(`pending-task HTTP ${response.status}`);
    const body = await response.json();
    const pending = body?.task;
    if (!pending?.id || !pending?.subtask_id) return;
    const recovered = {
      base_branch: pending.base_branch,
      description: pending.description,
      repo_url: pending.repo_url,
      subtask_id: pending.subtask_id,
      task_id: pending.id,
      title: pending.title,
      tool: pending.tool,
      attempt: pending.attempt,
      work_branch: pending.work_branch,
      cancellation: pending.cancellation,
    };
    if (acceptTask(ws, recovered)) {
      console.log(`[e2e-agent] recovered running subtask ${pending.subtask_id}`);
    }
  } catch (err) {
    console.error('[e2e-agent] pending task recovery failed', err);
  }
}

function drainToolQueue(tool) {
  if (agentShutdown.signal.aborted) return;
  if (runningTools.has(tool)) return;
  const queue = taskQueuesByTool.get(tool) || [];
  const next = queue.shift();
  if (!next) return;
  if (!paraReports.claimExecution(next.task)) {
    paraReports.record(next.task, { status: 'running', progress: 0,
      content: 'executor_restart_requires_reconciliation：该尝试已启动过，先核对原进程、提交及产物，未重复执行。' });
    void paraReports.drain();
    taskRuns.delete(executionKey(next.task));
    setImmediate(() => drainToolQueue(tool));
    return;
  }
  runningTools.add(tool);
  runningTaskIdsByTool.set(tool, String(next.task?.task_id || ''));
  publishToolStatus(next.ws);
  const pending = handleTask(next.ws, next.task)
    .catch((err) => {
      console.error('[e2e-agent] task error', err);
      return failTask(
        next.ws,
        next.task,
        `[e2e-agent] 未捕获任务异常: ${err instanceof Error ? err.message : String(err)}`,
      );
    })
    .finally(async () => {
      const key = executionKey(next.task);
      const run = taskRuns.get(key);
      try { if (run) await reportTaskCancellation(run); }
      catch (error) { console.error('[e2e-agent] cancellation receipt remains unconfirmed', error.message); }
      runningTaskPromises.delete(pending);
      taskExecutionReceipts.delete(next.task);
      taskExecutionReceiptsRecorded.delete(next.task);
      taskRuns.delete(key);
      taskExecutionStarted.delete(next.task);
      const subtaskId = String(next.task?.subtask_id || '').trim();
      if (subtaskId) knownSubtasks.delete(subtaskId);
      credentialVault.revokeTask(String(next.task?.task_id || ''), 'task_finished');
      runningTools.delete(tool);
      runningTaskIdsByTool.delete(tool);
      publishToolStatus(next.ws);
      setImmediate(() => drainToolQueue(tool));
      setTimeout(() => recoverPendingTask(next.ws), 500);
    });
  runningTaskPromises.add(pending);
}

function toolExecutionStatus(tool, installed) {
  if (pausedByOpenCodePolicy(tool)) return 'disabled';
  if (!installed) return 'not_installed';
  const queued = (taskQueuesByTool.get(tool) || []).length > 0;
  return runningTools.has(tool) || queued ? 'running' : 'idle';
}

let preflight = {};
let preflightPending = false;
function publishToolStatus(ws, refresh = true) {
  if (agentShutdown.signal.aborted) return;
  void controlReceipts.drain();
  void paraReports.drain();
  const openCodeBin = openCodeExecutable();
  const openCodeReady = isOpenCodeReady();
  if (refresh && !preflightPending) {
    preflightPending = true;
    probeTools({ codex: resolveCodexAgentBin(), cursor: resolveCursorAgentBin(),
      trae: resolveTraeAgentBin(), claude_code: resolveClaudeAgentBin(), opencode: openCodeReady ? openCodeBin : undefined })
      .then((result) => { preflight = result; publishToolStatus(ws, false); })
      .finally(() => { preflightPending = false; });
  }
  const installed = { trae: traeAgentAvailable(), codex: codexAgentAvailable(),
    cursor: cursorAgentAvailable(), claude_code: claudeAgentAvailable(), opencode: openCodeReady };
  send(ws, {
    type: 'tool_status',
    tools: supportedToolNames.map(tool => ({
      tool_name: tool,
      status: tool === 'opencode' && openCodeBin && !openCodeReady
        ? 'disabled'
        : toolExecutionStatus(tool, preflight[tool]?.ok ?? installed[tool]),
      current_task: activeTaskId(runningTaskIdsByTool.get(tool), taskQueuesByTool.get(tool)),
    })),
    capabilities: {
      ...defaultCapabilities(),
      e2e_agent: true,
      ...(process.env.GITHUB_ACTIONS === 'true' ? {
        github_actions: true,
        github_request_id: process.env.PARA_GITHUB_REQUEST_ID,
        github_run_id: process.env.GITHUB_RUN_ID,
        github_run_attempt: process.env.GITHUB_RUN_ATTEMPT,
        github_stage: process.env.PARA_GITHUB_STAGE,
      } : {}),
      platform: process.platform === 'darwin' ? 'macos' : process.platform === 'win32' ? 'windows' : process.platform,
      tool_preflight: preflight,
      control_reports: process.env.XCMAX_CONTROL_REPORTS_ENABLED === '1',
      task_cancellation: process.env.XCMAX_CONTROL_REPORTS_ENABLED === '1' ? ['codex'] : [],
      supports_exact_commit: true,
      trae_cli: installed.trae,
      cursor_agent_cli: installed.cursor,
      codex_cli: installed.codex,
      claude_cli: installed.claude_code,
      opencode_cli: installed.opencode,
      opencode_credential_isolation: openCodeReady ? OPENCODE_CREDENTIAL_ISOLATION : null,
    },
  });
}

function connect() {
  if (agentShutdown.signal.aborted) return;
  const ws = new WebSocket(wsUrl);
  ws.on('open', () => {
    activeSocket = ws;
    for (const payload of pendingTaskLogs.splice(0)) ws.send(JSON.stringify(payload));
    console.log('[e2e-agent] online');
    publishToolStatus(ws);
    recoverPendingTask(ws);
  });
  ws.on('message', (raw) => {
    try {
      const msg = JSON.parse(String(raw));
      if (msg.type === 'execute_task') {
        acceptTask(ws, msg);
      }
      if (msg.type === 'cancel_task') requestTaskCancellation(msg);
    } catch (err) {
      console.error('[e2e-agent] bad message', err);
    }
  });
  ws.on('close', () => {
    if (activeSocket === ws) activeSocket = undefined;
    console.log('[e2e-agent] disconnected, retry in 3s');
    setTimeout(connect, 3000);
  });
  ws.on('error', (err) => console.error('[e2e-agent] ws error', err.message));
  const heartbeat = setInterval(() => {
    if (ws.readyState !== WebSocket.OPEN) {
      clearInterval(heartbeat);
      return;
    }
    publishToolStatus(ws);
  }, 30_000);
}

export function startParaAgent() {
if (process.argv.includes('--spawn')) {
  const child = spawn(process.execPath, [new URL(import.meta.url).pathname], {
    detached: true,
    stdio: 'ignore',
    env: process.env,
  });
  child.unref();
  console.log(`[e2e-agent] spawned pid ${child.pid}`);
} else {
  // Control readback stays live while the Para WebSocket is disconnected. This
  // uses the original authenticated receipt route, never a guessed Para API.
  const controls = setInterval(() => {
    void controlReceipts.poll();
    void controlReceipts.drain();
  }, 5000);
  for (const signal of ['SIGTERM', 'SIGINT']) process.once(signal, () => {
    if (agentShutdown.signal.aborted) return;
    agentShutdown.abort(new Error('agent_shutdown'));
    clearInterval(controls);
    Promise.allSettled([...runningTaskPromises]).then(() => process.exit(signal === 'SIGINT' ? 130 : 143));
  });
  gcStaleWorkspaces();
  connect();
}

}

if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) startParaAgent();
