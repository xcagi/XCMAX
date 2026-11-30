import test from 'node:test';
import assert from 'node:assert/strict';
import { execFile, execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { promisify } from 'node:util';
import vm from 'node:vm';
import { sourceIdentity } from './control_git_handoff.mjs';
import {
  buildPushedPrRequest, describePushedPrFailure, ensurePullRequestForPushedBranch,
  parseGithubRepoFull, pushedPrBaseBranch, readGithubRepositoryIdentity, requirePrUrlAfterPush, shouldOpenPrForPushedTask,
} from './pushed_branch_pr.mjs';

const task = {
  task_id: 'f71572cc', subtask_id: '09d6d188', work_branch: 'devfleet/codex/sub-1-adc0ac',
  base_branch: 'main', repo_url: 'https://github.com/42433422/XCMAX.git', auto_merge: false,
  title: '工单 40 提交人身份', description: '客户原文不应进入 PR 正文',
};

const repo = 'xcagi/XCMAX', repoId = 1262665373, head = 'a'.repeat(40), prUrl = `https://github.com/${repo}/pull/2410`;
const request = () => buildPushedPrRequest(task, {}, head);
const verifiedPr = (sha = head) => ({ url: prUrl, number: '2410', repository: repo, repository_id: repoId, head_sha: sha });
const snapshot = (sha = head) => ({
  number: 2410, html_url: prUrl, state: 'open', auto_merge: null,
  head: { ref: task.work_branch, sha, repo: { full_name: repo, id: repoId } },
  base: { ref: 'main', repo: { full_name: repo, id: repoId } }, labels: [{ name: 'hold-merge' }],
});

function github({ list = [{ number: 2410, url: prUrl }], pr = snapshot(), remoteHead = head,
  fail = '', createUrl = prUrl, afterRead = () => {} } = {}) {
  const calls = [];
  const run = async args => {
    calls.push(args);
    if (fail && args.join(' ').includes(fail)) throw new Error('GitHub read unavailable');
    if (args[0] === 'api' && [`repos/${repo}`, 'repos/42433422/XCMAX'].includes(args[1])) {
      return JSON.stringify({ id: repoId, full_name: repo });
    }
    if (args[0] === 'pr' && args[1] === 'list') return typeof list === 'string' ? list : JSON.stringify(list);
    if (args[0] === 'pr' && args[1] === 'create') return createUrl + '\n';
    if (args[0] === 'api' && args[1].includes('/git/ref/')) {
      return JSON.stringify({ ref: `refs/heads/${task.work_branch}`, object: { type: 'commit', sha: remoteHead } });
    }
    if (args[0] === 'api' && args[1] === `repos/${repo}/pulls/2410`) {
      afterRead();
      return JSON.stringify(pr);
    }
    throw new Error(`Unexpected command: ${args.join(' ')}`);
  };
  return { run, calls, creates: () => calls.filter(args => args[0] === 'pr' && args[1] === 'create') };
}

test('auto_merge=0 的 GitHub 代码任务 push 后必须开 PR；auto_merge=true 交给 merge-worker', () => {
  assert.deepEqual(shouldOpenPrForPushedTask(task, {}), { open: true, reason: '' });
  assert.equal(shouldOpenPrForPushedTask({ ...task, auto_merge: true }, {}).open, false);
  assert.equal(shouldOpenPrForPushedTask(task, { DEVFLEET_OPEN_PR_ON_PUSH: '0' }).reason, 'disabled_by_env');
  assert.equal(shouldOpenPrForPushedTask({ ...task, repo_url: '/tmp/bare.git' }, {}).reason, 'not_github_repo');
  assert.equal(parseGithubRepoFull('git@github.com:42433422/XCMAX.git'), '42433422/XCMAX');
  assert.equal(pushedPrBaseBranch({ base_branch: 'a'.repeat(40) }), 'main');
});

test('PR 带 hold-merge、不开 auto-merge，标题正文不含任务标题与描述', async () => {
  const gh = github({ list: [] });
  const result = await ensurePullRequestForPushedBranch(request(), gh.run);
  assert.deepEqual(result, { ...verifiedPr(), created: true });
  const create = gh.creates()[0];
  assert.equal(create[create.indexOf('--label') + 1], 'hold-merge'); assert.equal(create.includes('--auto'), false);
  assert.equal(create[create.indexOf('--body') + 1].includes('客户原文'), false);
  assert.equal(create[create.indexOf('--title') + 1], 'devfleet: Para 任务 f71572cc 产物（devfleet/codex/sub-1-adc0ac）');
  assert.deepEqual(gh.calls.at(-1), ['api', `repos/${repo}/pulls/2410`]);
});

test('已有 open PR 时复用，不重复创建；gh 认证失败给出明确原因', async () => {
  const gh = github();
  const result = await ensurePullRequestForPushedBranch(request(), gh.run);
  assert.equal(result.created, false);
  assert.equal(gh.creates().length, 0);
  const listed = gh.calls.find(args => args[0] === 'pr' && args[1] === 'list');
  assert.equal(listed[listed.indexOf('--limit') + 1], '2');
  assert.equal(listed[listed.indexOf('--repo') + 1], repo);
  assert.match(describePushedPrFailure(new Error('HTTP 401: Bad credentials')), /GitHub 认证失败/);
});

test('GitHub 临时执行器的 PR 引用原 Issue，保留客户验收与仓库边界', () => {
  const env = { GITHUB_ACTIONS: 'true', GITHUB_REPOSITORY: '42433422/XCMAX', PARA_GITHUB_ISSUE_NUMBER: '123' };
  const request = buildPushedPrRequest(task, env);
  assert.match(request.body, /Refs #123/);
  assert.doesNotMatch(request.body, /Closes|客户原文|提交人身份/);
  assert.doesNotMatch(buildPushedPrRequest(task, { ...env, GITHUB_REPOSITORY: 'elsewhere/repo' }).body, /Refs/);
});

test('系统侧硬门：该开 PR 却没有 URL 必须 fail-closed', () => {
  assert.equal(requirePrUrlAfterPush(task, '').ok, false);
  assert.match(requirePrUrlAfterPush(task, '').reason, /pushed_without_pr/);
  assert.equal(requirePrUrlAfterPush(task, verifiedPr(), {}, head).ok, true);
  assert.equal(requirePrUrlAfterPush(task, verifiedPr(), {}, 'b'.repeat(40)).ok, false);
  assert.equal(requirePrUrlAfterPush(task, prUrl, {}, head).ok, false);
  assert.equal(requirePrUrlAfterPush({ ...task, auto_merge: true }, '').ok, true);
});


test('PR 创建失败时，受管回执和 WebSocket 都只能报告 failed；成功后才可完成', async () => {
  const source = readFileSync(new URL('./para_e2e_agent.mjs', import.meta.url), 'utf8');
  const section = (start, end) => {
    const declaration = name => source.match(new RegExp(`^(?:export )?async function ${name}\\(`, 'm'))?.index;
    const begin = declaration(start), finish = declaration(end);
    assert.ok(Number.isInteger(begin) && Number.isInteger(finish) && finish > begin,
      `missing or unordered runtime declarations: ${start}, ${end}`);
    return source.slice(begin, finish);
  };
  for (const pr of [null, verifiedPr()]) {
    const reports = [], messages = [];
    const context = vm.createContext({ requirePrUrlAfterPush, console, process,
      taskSignal: () => new AbortController().signal,
      taskRuns: new Map(), executionKey: () => 'isolated-test',
      openPullRequestAfterPush: async () => pr, paraReports: { handles: () => true },
      sourceIdentity: async (_, expected) => { assert.equal(expected, head); return { commit_sha: head }; },
      postTaskReport: async (_, report) => reports.push(report),
      send: (_, message) => messages.push(message), requestMergeOnComplete: async () => {},
    });
    vm.runInContext(section('settleAfterPush', 'openPullRequestAfterPush')
      + section('reportCodeIdentity', 'handleTask'), context);
    assert.equal(await context.settleAfterPush(null, task, '/task', 'base',
      { pushed: true, commit_sha: head, target: 'declared_repository' }, 'pushed'), Boolean(pr));
    const expected = pr ? 'completed' : 'failed';
    assert.deepEqual(reports.map(report => report.status), [expected]);
    assert.deepEqual(messages.filter(message => message.type === 'task_progress').map(message => message.status), [expected]);
  }
});

test('GitHub 主机精确匹配，错误仓库或伪 URL 不能通过 URL 门禁', () => {
  for (const url of [`https://evilgithub.com/${repo}`, `https://github.com.evil/${repo}`,
    `https://github.com@evil.example/${repo}`, `https://evil.example/github.com/${repo}`]) {
    assert.equal(parseGithubRepoFull(url), '');
  }
  assert.equal(parseGithubRepoFull(`ssh://git@github.com/${repo}.git`), repo);
  for (const value of ['success', 'https://github.com/other/XCMAX/pull/1']) {
    assert.equal(requirePrUrlAfterPush(task, value).ok, false);
  }
});

test('候选 SHA 必须显式传入，不能采信任务自报字段', async () => {
  const gh = github();
  await assert.rejects(ensurePullRequestForPushedBranch(buildPushedPrRequest({ ...task, candidate_sha: head }), gh.run), /candidate_identity_required/);
  assert.equal(gh.calls.length, 0);
});

for (const [name, change] of [
  ['旧 HEAD', pr => { pr.head.sha = 'b'.repeat(40); }],
  ['错误 base', pr => { pr.base.ref = 'integration'; }],
  ['错误 head 分支', pr => { pr.head.ref = 'another-branch'; }],
  ['同名 fork 分支', pr => { pr.head.repo.full_name = 'other/XCMAX'; }],
  ['仓库名相同但 head ID 不同', pr => { pr.head.repo.id = repoId + 1; }],
  ['仓库名相同但 base ID 不同', pr => { pr.base.repo.id = repoId + 1; }],
  ['错误 base 仓库', pr => { pr.base.repo.full_name = 'other/XCMAX'; }],
  ['缺少仓库身份', pr => { delete pr.head.repo; }],
  ['已经关闭', pr => { pr.state = 'closed'; }],
  ['缺少 hold-merge', pr => { pr.labels = []; }],
  ['已开启自动合并', pr => { pr.auto_merge = { enabled_by: {} }; }],
  ['缺少自动合并状态', pr => { delete pr.auto_merge; }],
  ['错误 PR URL', pr => { pr.html_url = 'https://github.com/other/XCMAX/pull/2410'; }],
]) {
  test(`已有 PR ${name}时拒绝完成且不再创建`, async () => {
    const pr = snapshot(); change(pr);
    const gh = github({ pr });
    await assert.rejects(ensurePullRequestForPushedBranch(request(), gh.run), /identity_or_hold_mismatch/);
    assert.equal(gh.creates().length, 0);
  });
}

test('列表读取失败、空响应、缺字段或多个候选均不能视为无 PR 后创建', async () => {
  for (const options of [{ fail: 'pr list' }, { list: '' }, { list: {} }, { list: [null] },
    { list: [{ number: 2410 }] }, { list: [{ number: 2410, url: prUrl }, { number: 2411, url: prUrl }] }]) {
    const gh = github(options);
    await assert.rejects(ensurePullRequestForPushedBranch(request(), gh.run));
    assert.equal(gh.creates().length, 0);
  }
});

test('远端分支或已有 PR 读取失败、远端 HEAD 陈旧时拒绝，不创建替代 PR', async () => {
  for (const options of [{ fail: '/git/ref/' }, { fail: '/pulls/2410' }, { remoteHead: 'b'.repeat(40) }]) {
    const gh = github(options);
    await assert.rejects(ensurePullRequestForPushedBranch(request(), gh.run));
    assert.equal(gh.creates().length, 0);
  }
});

test('新建后身份不匹配或回读失败只报告失败，不重复创建或采信创建文本', async () => {
  for (const options of [{ fail: '/pulls/2410' }, { pr: snapshot('b'.repeat(40)) },
    { createUrl: 'https://github.com/other/XCMAX/pull/2410' }]) {
    const gh = github({ list: [], ...options });
    await assert.rejects(ensurePullRequestForPushedBranch(request(), gh.run));
    assert.equal(gh.creates().length, 1);
  }
});

const runtimeSource = readFileSync(new URL('./para_e2e_agent.mjs', import.meta.url), 'utf8');
function codeSection(start, end) {
  const declaration = name => runtimeSource.match(new RegExp(`^(?:export )?(?:async )?function ${name}\\(`, 'm'))?.index;
  const begin = declaration(start), finish = declaration(end);
  assert.ok(Number.isInteger(begin) && Number.isInteger(finish) && finish > begin, `missing runtime declarations: ${start}, ${end}`);
  return runtimeSource.slice(begin, finish);
}

function gitFixture(t) {
  const root = mkdtempSync(join(tmpdir(), 'para-publication-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const origin = join(root, 'origin.git'), backup = join(root, 'recovery.git');
  const seed = join(root, 'seed'), work = join(root, 'work');
  const env = { ...process.env, GIT_CONFIG_NOSYSTEM: '1', GIT_CONFIG_GLOBAL: '/dev/null',
    GIT_AUTHOR_NAME: 'Local Test', GIT_AUTHOR_EMAIL: 'test@example.invalid',
    GIT_COMMITTER_NAME: 'Local Test', GIT_COMMITTER_EMAIL: 'test@example.invalid', GIT_TERMINAL_PROMPT: '0' };
  const git = (cwd, ...args) => execFileSync('git', args, { cwd, env, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }).trim();
  const commit = (cwd, file) => { writeFileSync(join(cwd, file), file); git(cwd, 'add', file); git(cwd, 'commit', '-m', file); return git(cwd, 'rev-parse', 'HEAD'); };
  mkdirSync(seed); git(root, 'init', '--bare', origin); git(seed, 'init', '-b', 'main');
  const base = commit(seed, 'base.txt');
  git(seed, 'remote', 'add', 'origin', origin); git(seed, 'push', 'origin', `HEAD:refs/heads/${task.work_branch}`);
  git(root, 'clone', '--branch', task.work_branch, origin, work);
  return { root, origin, backup, seed, work, env, git, commit, base };
}

function runtime(fixture, gh = github(), overrides = {}) {
  const reports = [], messages = [], gitCalls = [];
  const git = async (cwd, args) => {
    gitCalls.push(args);
    return (await promisify(execFile)('git', args, { cwd, env: fixture.env })).stdout.trim();
  };
  const context = vm.createContext({ buildPushedPrRequest, describePushedPrFailure, ensurePullRequestForPushedBranch,
    parseGithubRepoFull, readGithubRepositoryIdentity, requirePrUrlAfterPush, shouldOpenPrForPushedTask, sourceIdentity,
    existsSync, mkdirSync, realpathSync, isAbsolute, resolve, fileURLToPath, process,
    console: { log() {}, error() {} }, bareRepo: fixture.backup, git,
    gitMaybe: async (cwd, args) => { try { return await git(cwd, args); } catch { return ''; } },
    execFileAsync: async (exe, args) => exe === 'gh' ? { stdout: await gh.run(args) }
      : promisify(execFile)(exe, args, { env: fixture.env }),
    taskSignal: () => new AbortController().signal, taskRuns: new Map(), executionKey: () => 'test',
    checkTaskControl: async () => {}, candidateMode: () => false,
    postTaskReport: async (_, report) => reports.push(report), send: (_, message) => messages.push(message),
    requestMergeOnComplete: async () => { throw new Error('unexpected auto-merge'); }, ...overrides,
  });
  vm.runInContext(codeSection('headMovedFromBase', 'waitForMeaningfulChanges')
    + codeSection('publicationDestination', 'autoFormatPythonFiles') + codeSection('finalizeTask', 'settleCandidate')
    + codeSection('settleAfterPush', 'checkTaskControl'), context);
  return { context, reports, messages, gitCalls, gh };
}

for (const alreadyCommitted of [true, false]) {
  test(`真实 Git 非快进拒绝：${alreadyCommitted ? '工具已提交' : '代理提交'}路径仅备份，不能 completed`, async t => {
    const f = gitFixture(t);
    f.commit(f.seed, 'another-worker.txt'); f.git(f.seed, 'push', 'origin', `HEAD:refs/heads/${task.work_branch}`);
    const remote = f.git(f.origin, 'rev-parse', `refs/heads/${task.work_branch}`);
    if (alreadyCommitted) f.commit(f.work, 'candidate.txt'); else writeFileSync(join(f.work, 'candidate.txt'), 'candidate');
    const run = runtime(f);
    assert.equal(await run.context.finalizeTask(null, { ...task, repo_url: pathToFileURL(f.origin).href }, f.work, f.base), false);
    const candidate = f.git(f.work, 'rev-parse', 'HEAD');
    assert.notEqual(candidate, remote);
    assert.equal(f.git(f.origin, 'rev-parse', `refs/heads/${task.work_branch}`), remote);
    assert.equal(f.git(f.backup, 'rev-parse', `refs/heads/${task.work_branch}`), candidate);
    assert.deepEqual(run.reports.map(r => r.status), ['failed']);
    assert.deepEqual(run.messages.filter(m => m.type === 'task_progress').map(m => m.status), ['failed']);
    assert.equal(run.gh.calls.length, 0);
  });
}

test('真实 Git 正常指定目标发布冻结 HEAD，工具切换分支不会误推旧命名分支', async t => {
  const f = gitFixture(t); f.git(f.work, 'checkout', '-b', 'tool-output');
  const candidate = f.commit(f.work, 'candidate.txt'), run = runtime(f);
  const publication = await run.context.pushBranch(f.work, task.work_branch, f.origin);
  assert.equal(publication.pushed, true); assert.equal(publication.commit_sha, candidate);
  assert.equal(f.git(f.origin, 'rev-parse', `refs/heads/${task.work_branch}`), candidate);
  assert.equal(f.git(f.work, 'rev-parse', task.work_branch), f.base);
  assert.equal(await run.context.settleAfterPush(null, { ...task, repo_url: f.origin }, f.work, f.base, publication, 'published'), true);
  const receipt = JSON.parse(run.reports[0].content);
  assert.equal(receipt.commit_sha, candidate); assert.equal(receipt.publication_target, 'declared_repository');
});

test('无 repo_url 且无 origin 的离线任务保留本地 bare 交接，并明确回执来源', async t => {
  const f = gitFixture(t); f.git(f.work, 'remote', 'remove', 'origin');
  const candidate = f.commit(f.work, 'offline.txt'), run = runtime(f);
  const offline = { ...task, repo_url: '' };
  assert.equal(await run.context.finalizeTask(null, offline, f.work, f.base), true);
  assert.equal(f.git(f.backup, 'rev-parse', `refs/heads/${task.work_branch}`), candidate);
  const receipt = JSON.parse(run.reports[0].content);
  assert.equal(receipt.commit_sha, candidate); assert.equal(receipt.publication_target, 'local_recovery');
  assert.equal(run.gh.calls.length, 0);
});

for (const multiple of [false, true]) {
  test(`工具${multiple ? '添加多个 push URL' : '改写 origin'}时拒绝错误目标，只保全本地副本`, async t => {
    const f = gitFixture(t), other = join(f.root, 'other.git'); f.git(f.root, 'init', '--bare', other);
    const candidate = f.commit(f.work, 'candidate.txt');
    if (multiple) {
      f.git(f.work, 'config', '--add', 'remote.origin.pushurl', f.origin);
      f.git(f.work, 'config', '--add', 'remote.origin.pushurl', other);
    } else f.git(f.work, 'remote', 'set-url', 'origin', other);
    const run = runtime(f), publication = await run.context.pushBranch(f.work, task.work_branch, f.origin);
    assert.equal(publication.pushed, false);
    assert.equal(f.git(f.origin, 'rev-parse', `refs/heads/${task.work_branch}`), f.base);
    assert.equal(f.git(other, 'for-each-ref'), '');
    assert.equal(f.git(f.backup, 'rev-parse', `refs/heads/${task.work_branch}`), candidate);
  });
}

test('PR 核验后本地 HEAD 再变化时失败，不以新 SHA 冒充已发布候选', async t => {
  const f = gitFixture(t), candidate = f.commit(f.work, 'candidate.txt');
  const gh = github({ pr: snapshot(candidate), remoteHead: candidate, afterRead: () => f.commit(f.work, 'later.txt') });
  const run = runtime(f, gh);
  assert.equal(await run.context.settleAfterPush(null, task, f.work, f.base,
    { pushed: true, commit_sha: candidate, target: 'declared_repository' }, 'published'), false);
  assert.deepEqual(run.reports.map(r => r.status), ['failed']);
  assert.match(run.reports[0].content, /handoff_commit_mismatch/);
});

test('旧 slug 经 API 解析为同一仓库后，canonical PR 身份可贯穿最终回执', async t => {
  const f = gitFixture(t), candidate = f.commit(f.work, 'candidate.txt');
  const gh = github({ pr: snapshot(candidate), remoteHead: candidate }), run = runtime(f, gh);
  assert.equal(await run.context.settleAfterPush(null, task, f.work, f.base,
    { pushed: true, commit_sha: candidate, target: 'declared_repository' }, 'published'), true);
  assert.deepEqual(gh.calls[0], ['api', 'repos/42433422/XCMAX']);
  const receipt = JSON.parse(run.reports[0].content);
  assert.equal(receipt.repository, 'xcagi/XCMAX'); assert.equal(receipt.repository_id, repoId);
  assert.equal(receipt.pr_url, prUrl); assert.equal(receipt.commit_sha, candidate);
});

test('origin 迁仓只接受 API 证明的同仓库 ID，拒绝同名不同 ID', async t => {
  const f = gitFixture(t), candidate = f.commit(f.work, 'candidate.txt');
  for (const sameId of [false, true]) {
    const gh = github(), run = runtime(f, gh, {
      git: async (cwd, args) => {
        if (args[0] === 'remote') return `https://github.com/${repo}.git`;
        return f.git(cwd, ...args.map(value => value === task.repo_url ? f.origin : value));
      },
      execFileAsync: async (exe, args) => exe === 'gh'
        ? { stdout: JSON.stringify({ full_name: repo, id: args[1] === 'repos/42433422/XCMAX' || sameId ? repoId : repoId + 1 }) }
        : promisify(execFile)(exe, args, { env: f.env }),
    });
    const publication = await run.context.pushBranch(f.work, task.work_branch, task.repo_url);
    assert.equal(publication.pushed, sameId);
    assert.equal(f.git(f.origin, 'rev-parse', `refs/heads/${task.work_branch}`), sameId ? candidate : f.base);
  }
});

test('指定远端失败时仅保全副本，异常日志不暴露命令中的目标凭据', async t => {
  const f = gitFixture(t), candidate = f.commit(f.work, 'candidate.txt'), logs = [];
  const token = 'fake-publication-secret';
  const destination = `https://${token}@github.com/${repo}.git`;
  const run = runtime(f, github(), {
    console: { log: value => logs.push(value), error: value => logs.push(value) },
    git: async (cwd, args) => {
      if (args[0] === 'remote') return destination;
      if (args.includes(destination)) throw new Error(`push failed: ${destination}`);
      return f.git(cwd, ...args);
    },
  });
  const publication = await run.context.pushBranch(f.work, task.work_branch, destination);
  assert.equal(publication.pushed, false);
  assert.equal(f.git(f.backup, 'rev-parse', `refs/heads/${task.work_branch}`), candidate);
  assert.equal(logs.join('\n').includes(token), false);
});
