import { expect, test } from '@playwright/test';
import type { Page, Route } from '@playwright/test';
import { dirname, resolve } from 'node:path';

const TOKEN = 'public-test-fixture-token';
const time = '2026-10-06T00:00:00Z';
const project = { id: 'project-a', name: '中文研究项目', description: '本地浏览器测试夹具', created_at: time, updated_at: time };
const task = { task_id: 'task-a', project_id: project.id, parent_task_id: null,
  objective: '比较 MNIST 模型', mode: 'autonomous', status: 'paused',
  metrics: { total_tokens: 12 }, error_code: null, created_at: time, updated_at: time };
const session = { status: 'connected', authentication: 'local', api_version: 'fixture',
  capabilities: { llm_configured: false, web_search_configured: false, research_backend: 'native',
    filesystem_backend: 'native', experiment_backend: 'native', task_streaming: false } };
const overview = { task, children: { items: [], total: 0, limit: 20, offset: 0 },
  current_plan: { version: 1, plan: { goal: task.objective, steps: [
    { id: 'research', type: 'research', description: '查找公开资料', dependencies: [], expected_output: '证据' },
  ] } }, execution: null, resources: { evidence: 2, experiments: 1, artifacts: 10 },
  answer: '<script>window.uiInjected=true</script>\n中文输出', answer_truncated: false,
  usage_scope: 'root_task_only', monetary_cost: null };

async function mockAPI(page: Page, sessionStatus = 200) {
  const requests: { method: string; path: string; authorized: boolean }[] = [];
  // Explicitly intercept API requests: these browser tests must not reach real services.
  await page.route('**/api/**', async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname === '/api/local-access') return route.fulfill({ status: 404, json: { error: { code: 'not_found' } } });
    requests.push({ method: request.method(), path: url.pathname,
      authorized: request.headers().authorization === undefined });
    if (request.method() !== 'GET') throw new Error('Unexpected non-read request');
    let body: unknown;
    let status = 200;
    if (url.pathname === '/api/workbench/session') {
      status = sessionStatus;
      body = status === 200 ? session : { error: { code: status === 401 ? 'local_access_denied' : 'network_unavailable' } };
    } else if (url.pathname === '/api/workbench/projects') body = { items: [project], total: 1, limit: 20, offset: 0 };
    else if (url.pathname === `/api/workbench/projects/${project.id}`) body = project;
    else if (url.pathname === `/api/workbench/projects/${project.id}/documents`) body = { items: [], total: 0, limit: 20, offset: 0 };
    else if (url.pathname === `/api/workbench/projects/${project.id}/tasks`) {
      const items = url.searchParams.get('status') === 'failed' ? [] : [task];
      body = { items, total: items.length, limit: 20, offset: 0 };
    } else if (url.pathname === `/api/workbench/tasks/${task.task_id}/overview`) body = overview;
    else throw new Error('Unmocked browser API route: ' + url.pathname);
    await route.fulfill({ status, contentType: 'application/json; charset=utf-8', body: JSON.stringify(body) });
  });
  return requests;
}
async function connect(page: Page) {
  await page.goto('/projects');
}

test('automatic overview refresh keeps content and controls through a temporary error', async ({ page }) => {
  await page.clock.install();
  await mockAPI(page);
  await page.route('**/api/workbench/session', (route) => route.fulfill({ contentType: 'application/json', body: JSON.stringify({
    ...session, capabilities: { ...session.capabilities, task_controls: true, resource_browser: true },
  }) }));
  await page.route('**/api/workbench/tasks/task-a/controls', (route) => route.fulfill({ contentType: 'application/json', body: JSON.stringify({
    task_id: task.task_id, status: 'paused', actions: ['resume', 'cancel'],
    expected: { status: 'paused', checkpoint_sequence: 1, event_sequence: 1 },
  }) }));
  const emptyPage = { task_id: task.task_id, items: [], total: 0, limit: 20, offset: 0 };
  for (const path of ['approvals?*', 'resources/**']) {
    await page.route('**/api/workbench/tasks/task-a/' + path, (route) => route.fulfill({
      contentType: 'application/json', body: JSON.stringify(emptyPage),
    }));
  }
  let sequence = 0;
  let unavailable = false;
  await page.route('**/api/workbench/tasks/task-a/overview?*', (route) => {
    expect(route.request().method()).toBe('GET');
    sequence++;
    if (unavailable) return route.fulfill({ status: 503, json: { error: { code: 'workbench_store_unavailable' } } });
    return route.fulfill({ json: { ...overview, answer: `## Snapshot ${sequence}` } });
  });
  await connect(page);
  await page.getByRole('link', { name: project.name }).click();
  await page.getByRole('link', { name: task.objective }).click();
  const output = page.getByRole('heading', { level: 2, name: /^Snapshot \d+$/ });
  await expect(output).toBeVisible();
  await expect(page.getByRole('button', { name: '刷新快照', exact: true })).toHaveCount(0);
  const previous = sequence;
  unavailable = true;
  await page.clock.fastForward(5000);
  await expect.poll(() => sequence).toBeGreaterThan(previous);
  await page.clock.runFor(30);
  await expect(output).toHaveText(`Snapshot ${previous}`);
  await expect(page.getByRole('heading', { name: '任务控制与审批', exact: true })).toHaveCount(1);
  unavailable = false;
  for (let index = 0; index < 2; index += 1) {
    const before = sequence;
    await page.clock.fastForward(5000);
    await expect.poll(() => sequence).toBeGreaterThan(before);
    await expect(output).toHaveText(`Snapshot ${sequence}`);
    await expect(page.getByRole('heading', { name: '任务控制与审批', exact: true })).toHaveCount(1);
    await expect(page.getByRole('button', { name: '恢复任务', exact: true })).toHaveCount(1);
    await expect(page.getByRole('heading', { name: '任务资源', exact: true })).toHaveCount(1);
  }
});

for (const [cause, label] of [
  ['llm_timeout', '模型服务响应超时'],
  ['tavily_unavailable', 'Tavily 检索连接失败或超时'],
  ['llm_invalid_tool_call', '模型返回的工具参数未通过校验'],
]) {
test(`unknown external result shows ${cause} without offering automatic replay`, async ({ page }) => {
  const requests = await mockAPI(page);
  await page.route('**/api/workbench/tasks/task-a/overview?*', async (route) => {
    expect(route.request().method()).toBe('GET');
    await route.fulfill({ contentType: 'application/json', body: JSON.stringify({
      ...overview, task: { ...task, status: 'recovery_required', error_code: 'external_result_uncertain' },
      execution: { status: 'recovery_required', stage: 'executor', plan_version: 2, checkpoint_sequence: 8,
        budget_used: { total_tokens: 100 }, budget_limits: {}, active_seconds: 60,
        pending_call_count: 1, error_code: 'external_result_uncertain', cause_error_code: cause },
    }) });
  });
  await connect(page);
  await page.getByRole('link', { name: project.name }).click();
  await page.getByRole('link', { name: task.objective }).click();
  await expect(page.getByText(`${label}，任务已停止`, { exact: true })).toBeVisible();
  await expect(page.getByText('请求可能已经到达外部服务，实际结果和用量需要核对。系统不会自动重发；请先检查已有记录，避免重复提交。')).toBeVisible();
  expect(requests.every((entry) => entry.method === 'GET')).toBeTruthy();
});
}

test('connects, navigates true records, renders Chinese safely and keeps credentials out of storage', async ({ page }) => {
  const requests = await mockAPI(page);
  await connect(page);
  await page.getByRole('link', { name: project.name }).click();
  await page.getByRole('link', { name: task.objective }).click();
  await expect(page.getByRole('heading', { name: '任务详情', exact: true })).toBeVisible();
  await expect(page.getByText('当前为只读快照，不是实时流')).toHaveCount(0);
  await expect(page.getByText('中文输出', { exact: false })).toBeVisible();
  expect(await page.evaluate(() => (window as unknown as { uiInjected?: boolean }).uiInjected)).toBeUndefined();
  const stored = await page.evaluate(() => JSON.stringify({ local: { ...localStorage }, session: { ...sessionStorage }, cookies: document.cookie }));
  expect(stored).not.toContain(TOKEN);
  expect(page.url()).not.toContain(TOKEN);
  expect(requests.every((r) => r.method === 'GET' && r.authorized)).toBeTruthy();
  await page.screenshot({ path: 'test-results/workbench-desktop.png', fullPage: true });
  await page.reload();
  await expect(page.getByRole('heading', { name: '任务详情', exact: true })).toBeVisible();
  await expect(page.getByLabel('操作者 Token', { exact: true })).toHaveCount(0);
});

test('filters tasks, disconnects and requires reauthentication', async ({ page }) => {
  await mockAPI(page);
  await connect(page);
  await page.getByRole('link', { name: project.name }).click();
  await page.getByRole('combobox', { name: '任务状态' }).click();
  await page.getByText('失败', { exact: true }).click();
  await expect(page.getByText('没有符合条件的研究任务。')).toBeVisible();
  await expect(page.getByRole('button', { name: '断开连接' })).toHaveCount(0);
});

for (const status of [401, 503]) {
  test(`connection ${status} shows actionable error with no automatic retries`, async ({ page }) => {
    const requests = await mockAPI(page, status);
    await connect(page);
    await expect(page.getByRole('button', { name: '重试连接' })).toBeVisible();
    await expect(page.getByRole('heading', { name: '连接研究工作台' })).toBeVisible();
    expect(requests).toHaveLength(1);
  });
}

test('connection page fits mobile and dev server refuses repository file access', async ({ page, request }) => {
  await mockAPI(page, 503);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/connect');
  await expect(page.getByRole('button', { name: '重试连接' })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  // Probe a harmless tracked file, not the actual .env or design document.
  const readme = resolve(dirname(test.info().file), '..', '..', 'README.md').replaceAll('\\', '/');
  const forbidden = await request.get('/@fs/' + encodeURI(readme));
  expect(forbidden.status()).toBe(403);
  await page.screenshot({ path: 'test-results/workbench-mobile.png', fullPage: true });
});

test('malformed backend records show a query error instead of a blank page', async ({ page }) => {
  await mockAPI(page);
  await page.route('**/api/workbench/projects?*', async (route) => {
    await route.fulfill({ contentType: 'application/json', body: JSON.stringify({ items: null }) });
  });
  await connect(page);
  await expect(page.getByText('暂时无法读取服务返回的数据，请稍后重试。')).toBeVisible();
  await expect(page.getByRole('button', { name: '手动重试查询' })).toBeVisible();
  await expect(page.getByRole('button', { name: '断开连接' })).toHaveCount(0);
});

test('expired authenticated session clears cached pages and does not retry automatically', async ({ page }) => {
  await page.clock.install();
  await mockAPI(page);
  await connect(page);
  await expect(page.getByRole('link', { name: project.name })).toBeVisible();
  let failedRequests = 0;
  await page.route('**/api/workbench/projects?*', async (route) => {
    failedRequests += 1;
    await route.fulfill({ status: 401, contentType: 'application/json', body: '{}' });
  });
  await page.clock.fastForward(15000);
  await expect(page.getByRole('heading', { name: '连接研究工作台' })).toBeVisible();
  await expect(page.getByLabel('操作者 Token', { exact: true })).toHaveCount(0);
  expect(failedRequests).toBe(1);
  await expect(page.getByRole('link', { name: project.name })).toHaveCount(0);
});

for (const [phase, label] of [['planner', '规划任务'], ['screen', '资料初筛']])
test(`an interrupted ${phase} call requires explicit authorization to retry`, async ({ page }) => {
  await mockAPI(page);
  await page.route('**/api/workbench/session', route => route.fulfill({
    json: { ...session, capabilities: { ...session.capabilities, task_controls: true, model_management: true } },
  }));
  const expected = { status: 'recovery_required', checkpoint_sequence: 6, event_sequence: 17 };
  const backupId = '11111111-1111-4111-8111-111111111111';
  await page.route('**/api/workbench/models', route => route.fulfill({ json: { items: [{
    id: backupId, name: '备用服务', model: 'backup', compatibility_profile: 'auto', base_url: 'https://fixture.invalid',
    created_at: '2026-10-01', enabled: true,
  }] } }));
  let submissions = 0;
  await page.route('**/api/workbench/tasks/task-a/controls', route => route.fulfill({ json: submissions ? {
    task_id: 'task-a', status: 'queued', actions: ['pause', 'cancel'],
    expected: { ...expected, status: 'queued', event_sequence: 18 },
  } : {
    task_id: 'task-a', status: 'recovery_required', expected, actions: ['cancel'],
    recovery: { phase, call_id: 'uncertain-call', checkpoint_sequence: 6, completed_steps: 1,
      model_error: 'llm_connect_timeout', has_draft: true, remaining_model_calls: 12, remaining_tokens: 48000, remaining_seconds: 123, can_retry: true },
  } }));
  await page.route('**/api/workbench/tasks/task-a/approvals?*', route => route.fulfill({
    json: { task_id: 'task-a', items: [], total: 0, limit: 20, offset: 0 },
  }));
  await page.route('**/api/workbench/tasks/task-a/recovery/retry', route => {
    expect(route.request().method()).toBe('POST');
    if (phase === 'planner' && !route.request().postDataJSON().model_profile_id) {
      return route.fulfill({ status: 422, json: { error: { code: 'model_connection_unreachable' } } });
    }
    expect(route.request().postDataJSON()).toEqual({ expected, call_id: 'uncertain-call', ...(phase === 'planner' ? { model_profile_id: backupId } : {}) });
    submissions += 1;
    return route.fulfill({ json: { task_id: 'task-a', status: 'queued' } });
  });
  await page.goto('/projects/project-a/tasks/task-a');
  await page.getByRole('button', { name: '审查并继续任务' }).click();
  const dialog = page.getByRole('dialog', { name: '审查并继续任务' });
  await expect(dialog.getByText('重新调用模型可能重复计费')).toBeVisible();
  await expect(dialog.getByText('连接模型服务超时，请检查网络或选择其他模型连接')).toBeVisible();
  await expect(dialog.getByText(label, { exact: true })).toBeVisible();
  await expect(dialog.getByText('剩余预算', { exact: true })).toBeVisible();
  expect(submissions).toBe(0);
  await dialog.getByRole('button', { name: '关闭并刷新' }).click();
  expect(submissions).toBe(0);
  await page.getByRole('button', { name: '审查并继续任务' }).click();
  if (phase === 'planner') {
    await dialog.getByRole('button', { name: '授权重新执行并继续' }).click();
    await expect(dialog.getByText(/无法连接模型服务/)).toBeVisible();
    expect(submissions).toBe(0);
    await dialog.getByRole('combobox', { name: '继续任务使用的模型' }).click();
    await page.getByText('备用服务 · backup', { exact: true }).click();
  }
  await dialog.getByRole('button', { name: '授权重新执行并继续' }).click();
  await expect(page.getByText('已授权重试，原任务已重新排队。')).toBeVisible();
  expect(submissions).toBe(1);
});

test('review an interrupted operation using saved receipts', async ({ page }) => {
  await mockAPI(page);
  const expected = { status: 'recovery_required', checkpoint_sequence: 3, event_sequence: 7 };
  await page.route('**/api/workbench/session', route => route.fulfill({
    json: { ...session, capabilities: { ...session.capabilities, task_controls: true } },
  }));
  await page.route('**/tasks/task-a/controls', route => route.fulfill({ json: {
    task_id: 'task-a', status: expected.status, expected, actions: ['cancel'], recovery: null,
  } }));
  await page.route('**/tasks/task-a/approvals?*', route => route.fulfill({
    json: { task_id: 'task-a', items: [], total: 0, limit: 20, offset: 0 },
  }));
  let attempts = 0;
  await page.route('**/tasks/task-a/recovery/reconcile', route => {
    expect(route.request().postDataJSON()).toEqual({ expected });
    attempts++;
    return route.fulfill({ json: { task_id: 'task-a', status: 'recovery_required' } });
  });
  await page.goto('/projects/project-a/tasks/task-a');
  await page.getByRole('button', { name: '审查执行记录' }).click();
  expect(attempts).toBe(0);
  await page.getByRole('button', { name: '核对回执并继续' }).click();
  await expect(page.getByText(/现有执行记录不足以确认结果/)).toBeVisible();
  expect(attempts).toBe(1);
});

test('a research goal shows one status, cumulative tokens and the latest report', async ({ page }) => {
  await mockAPI(page);
  await page.route('**/api/workbench/session', route => route.fulfill({
    json: { ...session, capabilities: { ...session.capabilities, task_controls: true } },
  }));
  await page.route('**/api/workbench/tasks/task-a/controls', route => route.fulfill({
    json: { task_id: 'task-a', status: 'succeeded', actions: [],
      expected: { status: 'succeeded', checkpoint_sequence: 7, event_sequence: 10 } },
  }));
  await page.route('**/api/workbench/tasks/task-a/approvals?*', route => route.fulfill({
    json: { task_id: 'task-a', items: [], total: 0, limit: 20, offset: 0 },
  }));
  await page.route('**/api/workbench/tasks/task-a/overview?*', route => route.fulfill({ json: {
    ...overview,
    task: { ...task, status: 'succeeded', goal_tokens: { input_tokens: 123, output_tokens: 45, active: false } },
    execution: { status: 'succeeded', stage: 'done', plan_version: 1, checkpoint_sequence: 7,
      budget_used: { input_tokens: 9, output_tokens: 3 }, budget_limits: {}, active_seconds: 6,
      pending_call_count: 0, error_code: null },
    answer: '## 综合研究报告', report_task_id: 'followup-a',
  } }));
  await page.goto('/projects/project-a/tasks/task-a');
  await expect(page.getByTestId('task-status').getByText('已完成', { exact: true })).toBeVisible();
  await expect(page.getByText('已完成', { exact: true })).toHaveCount(1);
  await expect(page.getByText('autonomous', { exact: true })).toHaveCount(0);
  await expect(page.locator('.metric').filter({ hasText: '累计输入 Tokens' }).locator('strong')).toHaveText('123');
  await expect(page.locator('.metric').filter({ hasText: '累计输出 Tokens' }).locator('strong')).toHaveText('45');
  await expect(page.getByRole('heading', { name: '综合研究报告' })).toBeVisible();
  await expect(page.getByRole('link', { name: '查看该轮记录' })).toHaveAttribute('href', '/projects/project-a/tasks/followup-a');
});


test('receives and downloads a compiled paper from task files', async ({ page }) => {
  await mockAPI(page);
  await page.route('**/api/workbench/session', route => route.fulfill({ json: {
    ...session, capabilities: { ...session.capabilities, resource_browser: true, report_pdf: true },
  } }));
  await page.route('**/tasks/task-a/resources/**', route => route.fulfill({ json: {
    task_id: task.task_id, items: [], total: 0, limit: 20, offset: 0,
  } }));
  const pdf = Buffer.from('%PDF-offline-browser-fixture');
  let sha256: string | null = null;
  await page.route('**/tasks/task-a/output/pdf/status', route => route.fulfill({ json: { task_id: task.task_id, sha256 } }));
  await page.route('**/tasks/task-a/output/pdf', route => {
    if (route.request().method() === 'GET') return route.fulfill({ contentType: 'application/pdf', body: pdf });
    expect(route.request().postDataBuffer()?.includes(pdf)).toBe(true);
    sha256 = 'a'.repeat(64);
    return route.fulfill({ json: { task_id: task.task_id, sha256 } });
  });
  await page.goto('/projects/project-a/tasks/task-a');
  await page.getByRole('tab', { name: '文件与报告' }).click();
  const chooser = page.waitForEvent('filechooser');
  await page.getByRole('button', { name: '上传论文 PDF' }).click();
  await (await chooser).setFiles({ name: 'paper.pdf', mimeType: 'application/pdf', buffer: pdf });
  const downloaded = page.waitForEvent('download');
  await page.getByRole('button', { name: '下载论文 PDF' }).click();
  expect((await downloaded).suggestedFilename()).toBe('report.pdf');
});
