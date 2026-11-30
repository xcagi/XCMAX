/**
 * 推送后开 PR：auto_merge≠true 的代码任务 push 成功后，设备代理自己开一个带 hold-merge 的 PR。
 * 背景：工单 40 的 fix 推到 devfleet/codex/sub-1-adc0ac 后，auto_merge=0 路径没有任何消费者
 * （merge-worker 只处理 auto_merge=true），导致无 PR、无 CI，只能人工开 #2410。
 * 约束：不开 auto-merge、不加 risk 标签；合并仍须 CI 全绿 + 终极员工裁决。失败只记日志，不回滚已推送的分支。
 */

export const PUSHED_PR_LABELS = Object.freeze(['hold-merge']);

export function parseGithubRepoFull(repoUrl) {
  try {
    const raw = String(repoUrl || '').trim().replace(/^git@github\.com:/i, 'ssh://git@github.com/');
    const url = new URL(raw);
    if (url.hostname.toLowerCase() !== 'github.com' || url.search || url.hash
        || (url.port && !(url.protocol === 'ssh:' && url.port === '22'))
        || !['https:', 'http:', 'ssh:', 'git:'].includes(url.protocol)) return '';
    const match = url.pathname.match(/^\/([A-Za-z0-9-]+)\/([A-Za-z0-9_.-]+?)(?:\.git)?\/?$/);
    return match && !['.', '..'].includes(match[2]) ? `${match[1]}/${match[2]}` : '';
  } catch { return ''; }
}

export function pushedPrBaseBranch(task) {
  const base = String(task?.base_branch || '').trim();
  // 40 位 SHA 是交接校验基线，不是可开 PR 的分支。
  return !base || /^[0-9a-f]{40}$/i.test(base) ? 'main' : base;
}

export function shouldOpenPrForPushedTask(task, env = process.env) {
  if (env.DEVFLEET_OPEN_PR_ON_PUSH === '0') return { open: false, reason: 'disabled_by_env' };
  if (task?.auto_merge === true) return { open: false, reason: 'auto_merge_handled_by_merge_worker' };
  if (!String(task?.work_branch || '').trim()) return { open: false, reason: 'no_work_branch' };
  if (!parseGithubRepoFull(task?.repo_url)) return { open: false, reason: 'not_github_repo' };
  return { open: true, reason: '' };
}

export function buildPushedPrRequest(task, env = process.env, expectedHead = '') {
  const branch = String(task.work_branch).trim();
  const base = pushedPrBaseBranch(task);
  // 仓库公开：标题/正文都不带任务标题与描述（可能含工单原文/客户内容），只用任务 ID 与分支。
  const title = `devfleet: Para 任务 ${String(task.task_id || '').slice(0, 8)} 产物（${branch}）`;
  const issue = Number(env.PARA_GITHUB_ISSUE_NUMBER);
  const reference = env.GITHUB_ACTIONS === 'true' && env.GITHUB_REPOSITORY === parseGithubRepoFull(task.repo_url)
    && Number.isSafeInteger(issue) && issue > 0 ? `Refs #${issue}` : '';
  const body = [
    '## Para 派工产物（push 后自动开 PR）',
    '',
    `- 任务 ID：\`${task.task_id || ''}\``,
    `- 子任务 ID：\`${task.subtask_id || ''}\``,
    `- 工作分支：\`${branch}\` → 目标：\`${base}\``,
    '- 策略：auto_merge=0，已标 `hold-merge`；未开 auto-merge。',
    '- 合入条件：CI 全绿 + 终极员工判断符合发展方向后人工合入；超级员工不得自动合入或部署。',
    reference,
  ].join('\n');
  return { repoFull: parseGithubRepoFull(task.repo_url), branch, base, title, body, expectedHead };
}

function prNumber(url, repoFull) {
  const match = String(url || '').trim().match(/^https:\/\/github\.com\/([^/]+\/[^/]+)\/pull\/([1-9]\d*)$/i);
  const number = Number(match?.[2]);
  return match?.[1].toLowerCase() === repoFull.toLowerCase() && Number.isSafeInteger(number)
    ? number : 0;
}

export async function readGithubRepositoryIdentity(repoFull, execGh) {
  const repository = JSON.parse(String(await execGh(['api', `repos/${repoFull}`])));
  if (!Number.isSafeInteger(repository?.id) || repository.id < 1
      || typeof repository.full_name !== 'string'
      || parseGithubRepoFull(`https://github.com/${repository.full_name}`) !== repository.full_name) {
    throw new Error('pushed_pr_repository_identity_incomplete');
  }
  return { repository: repository.full_name, repository_id: repository.id };
}

/** execGh(args) → Promise<stdout>。只有精确来源身份一致的 PR 才能复用或确认创建。 */
export async function ensurePullRequestForPushedBranch(request, execGh) {
  const { branch, base, title, body, expectedHead } = request;
  if (!request.repoFull || !branch || !base || !/^[0-9a-f]{40}$/.test(expectedHead || '')) {
    throw new Error('pushed_pr_candidate_identity_required');
  }
  const identity = await readGithubRepositoryIdentity(request.repoFull, execGh);
  const repoFull = identity.repository;
  const listed = await execGh(['pr', 'list', '--repo', repoFull, '--head', branch, '--state', 'open',
    '--json', 'number,url', '--limit', '2']);
  const candidates = JSON.parse(String(listed));
  if (!Array.isArray(candidates) || candidates.length > 1) throw new Error('pushed_pr_candidates_ambiguous');
  const existing = candidates[0];
  if (candidates.length && (!existing || !Number.isSafeInteger(existing.number)
      || existing.number < 1 || prNumber(existing.url, repoFull) !== existing.number)) {
    throw new Error('pushed_pr_candidate_metadata_incomplete');
  }
  const ref = JSON.parse(String(await execGh(['api', `repos/${repoFull}/git/ref/heads/${encodeURIComponent(branch)}`])));
  if (ref?.ref !== `refs/heads/${branch}` || ref?.object?.type !== 'commit' || ref.object.sha !== expectedHead) {
    throw new Error('pushed_pr_remote_head_mismatch');
  }
  const url = existing?.url || String(await execGh(['pr', 'create', '--repo', repoFull, '--head', branch, '--base', base,
    '--title', title, '--body', body, '--label', PUSHED_PR_LABELS.join(',')]) || '').trim();
  const number = prNumber(url, repoFull);
  if (!number) throw new Error('pushed_pr_url_mismatch');
  const pr = JSON.parse(String(await execGh(['api', `repos/${repoFull}/pulls/${number}`])));
  const sameRepo = value => value?.id === identity.repository_id
    && typeof value.full_name === 'string' && value.full_name.toLowerCase() === repoFull.toLowerCase();
  if (pr?.number !== number || prNumber(pr.html_url, repoFull) !== number || pr.state !== 'open'
      || pr.head?.sha !== expectedHead || pr.head?.ref !== branch || pr.base?.ref !== base
      || !sameRepo(pr.head?.repo) || !sameRepo(pr.base?.repo)
      || !Array.isArray(pr.labels) || !pr.labels.some(label => label?.name === 'hold-merge')
      || pr.auto_merge !== null) {
    throw new Error('pushed_pr_identity_or_hold_mismatch');
  }
  return { url: pr.html_url, number: String(number), created: !existing, ...identity, head_sha: expectedHead };
}

export function describePushedPrFailure(err) {
  const text = String(err?.stderr || err?.message || err || '').slice(0, 400);
  if (/ENOENT/.test(text)) return `gh CLI 不存在：${text}`;
  if (/HTTP 401|authentication|gh auth login|Bad credentials/i.test(text)) {
    return `GitHub 认证失败（gh auth status 检查设备账号）：${text}`;
  }
  return text;
}

/** 系统侧硬门：该开 PR 却没有 URL → 任务必须失败（fail-closed），不得静默 completed。 */
export function requirePrUrlAfterPush(task, pr, env = process.env, expectedHead = '') {
  const decision = shouldOpenPrForPushedTask(task, env);
  if (!decision.open) return { ok: true, reason: decision.reason };
  if (/^[0-9a-f]{40}$/.test(expectedHead) && pr?.head_sha === expectedHead
      && Number.isSafeInteger(pr.repository_id) && pr.repository_id > 0
      && typeof pr.repository === 'string'
      && parseGithubRepoFull(`https://github.com/${pr.repository}`) === pr.repository
      && prNumber(pr.url, pr.repository) > 0 && prNumber(pr.url, pr.repository) === Number(pr.number)) {
    return { ok: true, reason: '' };
  }
  return {
    ok: false,
    reason: 'pushed_without_pr: 系统侧必须为 auto_merge≠true 的 GitHub 分支开 hold-merge PR；'
      + '开 PR 失败则任务失败（分支已保留，需人工开 PR 或修复 gh 认证）。',
  };
}
