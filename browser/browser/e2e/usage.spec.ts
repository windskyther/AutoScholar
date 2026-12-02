import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import type { UsageCounts, UsageSummary } from '../src/usage-types';

const zero: UsageCounts = { calls: 0, input_tokens: 0, output_tokens: 0, total_tokens: 0, unknown_usage_calls: 0, failed_calls: 0 };
const measured: UsageCounts = { calls: 8, input_tokens: 1200, output_tokens: 800, total_tokens: 2000, unknown_usage_calls: 1, failed_calls: 1 };
async function fixture(page: Page, empty = false, failure = false, includeLegacyMetrics = false) {
  const queries: URL[] = [];
  await page.route('**/api/**', async (route) => {
    const url = new URL(route.request().url());
    expect(route.request().method()).toBe('GET');
    expect(route.request().headers().authorization).toBeUndefined();
    if (url.pathname === '/api/local-access') return route.fulfill({ json: { mode: 'local_proxy' } });
    if (url.pathname.endsWith('/session')) return route.fulfill({ json: { status: 'connected', authentication: 'local', api_version: 'fixture',
      capabilities: { llm_configured: false, web_search_configured: false, task_streaming: false, research_backend: 'native', filesystem_backend: 'native', experiment_backend: 'native', model_usage: true } } });
    if (url.pathname === '/api/workbench/projects') return route.fulfill({ json: { items: [], total: 0, limit: 20, offset: 0 } });
    if (url.pathname === '/api/workbench/usage') {
      queries.push(url);
      if (failure) return route.fulfill({ status: 503, headers: { 'X-Request-ID': 'ff0cf6b9-e4cd-4d78-8aa4-5b864c2019c6' }, json: { error: { code: 'workbench_store_unavailable' } } });
      const days = Number(url.searchParams.get('days')) as UsageSummary['days'];
      const group = url.searchParams.get('group_by') as UsageSummary['group_by'];
      const legacyMetrics = includeLegacyMetrics ? {
        cached_input_tokens: 600, uncached_input_tokens: 400, cache_hit_rate: 0.6, unknown_cache_calls: 7,
        estimated_cny: 0.00285, estimated_usd: 0.00125, cost_known_calls: 2, unknown_cost_calls: 6,
      } : {};
      const summary: UsageSummary = { group_by: group, days, utc_offset_minutes: 480, recorded_since: '2026-11-07T00:00:00Z',
        trend_from: '2026-11-01', totals: empty ? zero : { ...measured, ...legacyMetrics },
        ...(includeLegacyMetrics ? { stages: [{ id: 'refining', label: 'refining', ...measured, ...legacyMetrics }] } : {}),
        groups: empty ? [] : [
          { id: group === 'api' ? 'reader' : 'model/中文 *', label: group === 'api' ? '阅读 API' : 'model/中文 *', ...measured, ...legacyMetrics },
        ], daily: Array.from({ length: days || 90 }, (_, index) => {
          const count = days || 90; const active = index - (count - 7);
          const tokens = active < 0 ? 0 : [100, 150, 250, 300, 400, 500, 300][active];
          return { date: new Date(Date.UTC(2026, 10, 8 - count + index)).toISOString().slice(0, 10),
            ...(empty || active < 0 ? zero : { calls: active === 6 ? 2 : 1, input_tokens: tokens * .6, output_tokens: tokens * .4,
              total_tokens: tokens, unknown_usage_calls: active === 6 ? 1 : 0, failed_calls: active === 5 ? 1 : 0 }), ...legacyMetrics };
        }),
        options: empty ? { apis: [], models: [] } : { apis: [{ id: 'reader', name: '阅读 API' }, { id: 'writer', name: '写作 API' }], models: ['model/中文 *', 'second-model'] }, has_more_groups: false };
      return route.fulfill({ json: summary });
    }
    throw new Error('Unexpected usage fixture request ' + url.pathname);
  });
  return queries;
}

test('usage shows token and call counts without cache or currency details from older responses', async ({ page }) => {
  await fixture(page, false, false, true);
  await page.goto('/usage');
  await expect(page.getByTestId('usage-totals')).toContainText('1,200');
  await expect(page.getByRole('region', { name: '研究阶段用量' })).toContainText('独立复筛');
  await page.getByRole('button', { name: '查看每日明细' }).click();
  const tokenHeaders = page.getByRole('columnheader', { name: '输出 Tokens', exact: true });
  await expect(tokenHeaders).toHaveCount(3);
  for (const header of await tokenHeaders.all()) await expect(header).toHaveCSS('text-align', 'right');
  await expect(page.getByRole('main').getByText(/缓存复用|已报告.*输入|缓存用量|费用估算|CNY|USD|已估算|缺少价格/)).toHaveCount(0);
  const distribution = page.getByRole('region', { name: '分组用量' });
  await expect(distribution.locator('.ant-table-pagination')).toHaveCount(0);
  const daily = page.locator('.usage-daily');
  await expect(daily.getByText('1–10 项，共 30 项', { exact: true })).toBeVisible();
  await daily.getByTitle('下一页', { exact: true }).click();
  await expect(daily.getByText('11–20 项，共 30 项', { exact: true })).toBeVisible();
  const table = distribution.locator('.ant-table');
  const header = distribution.getByRole('columnheader', { name: 'API 配置', exact: true });
  await expect(table).toHaveCSS('border-top-left-radius', '12px');
  await expect(table).toHaveCSS('border-top-color', 'rgb(145, 167, 227)');
  await expect(table).toHaveCSS('border-left-color', 'rgb(195, 207, 235)');
  await expect(table).toHaveCSS('background-color', 'rgb(250, 252, 255)');
  await expect(header).toHaveCSS('background-color', 'rgb(234, 240, 255)');
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: test.info().outputPath('usage-tables-light.png'), fullPage: true, animations: 'disabled' });
  await page.getByRole('button', { name: '切换到夜间模式' }).click();
  await expect(table).toHaveCSS('border-top-color', 'rgb(99, 119, 166)');
  await expect(table).toHaveCSS('border-left-color', 'rgb(62, 80, 110)');
  await expect(table).toHaveCSS('background-color', 'rgb(27, 34, 48)');
  await expect(header).toHaveCSS('background-color', 'rgb(39, 52, 74)');
  await page.screenshot({ path: test.info().outputPath('usage-tables-dark.png'), fullPage: true, animations: 'disabled' });
  await page.emulateMedia({ forcedColors: 'active' });
  await expect(table).toHaveCSS('box-shadow', 'none');
});

test('usage totals, dimension and API/model/date filters stay read-only and survive refresh', async ({ page }) => {
  const queries = await fixture(page);
  await page.goto('/usage');
  await expect(page.getByRole('heading', { name: '用量统计', exact: true })).toBeVisible();
  await expect(page.getByTestId('usage-totals')).toContainText('1,200');
  await expect(page.getByTestId('usage-totals')).toContainText('800');
  const options = page.locator('.usage-dimension .ant-segmented-item');
  const widths = await options.evaluateAll(items => items.map(item => item.getBoundingClientRect().width));
  expect(widths).toHaveLength(2);
  expect(Math.abs(widths[0] - widths[1])).toBeLessThan(1);
  await page.locator('.usage-section-heading').getByText('输出 Tokens', { exact: true }).click();
  await expect(page.getByRole('img', { name: '每日输出 Tokens趋势' })).toBeVisible();
  await page.locator('.usage-section-heading').getByText('输入 Tokens', { exact: true }).click();
  await page.getByText('按模型', { exact: true }).click();
  await expect(page.getByRole('heading', { name: '模型用量分布' })).toBeVisible();
  await page.getByLabel('API 配置', { exact: true }).click();
  await page.locator('.ant-select-dropdown:visible').getByTitle('阅读 API', { exact: true }).click();
  await expect.poll(() => queries.at(-1)?.searchParams.get('api_id')).toBe('reader');
  await page.getByLabel('模型筛选', { exact: true }).click();
  await page.locator('.ant-select-dropdown:visible').getByTitle('model/中文 *', { exact: true }).click();
  await expect.poll(() => queries.at(-1)?.searchParams.get('model')).toBe('model/中文 *');
  await page.getByLabel('时间范围', { exact: true }).click();
  await page.getByText('最近 7 天', { exact: true }).click();
  await expect.poll(() => queries.at(-1)?.searchParams.get('days')).toBe('7');
  await expect(page.getByRole('img', { name: '每日输入 Tokens趋势' })).toBeVisible();
  await page.reload();
  await expect(page.getByRole('heading', { name: '用量统计', exact: true })).toBeVisible();
});

test('usage charts and table fit a mobile viewport', async ({ page }) => {
  await fixture(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/usage');
  await expect(page.getByTestId('usage-totals')).toBeVisible();
  await expect(page.getByRole('img', { name: '每日输入 Tokens趋势' })).toBeVisible();
  const tableScrollArea = page.getByRole('region', { name: '分组用量' }).locator('.ant-table-content');
  expect(await tableScrollArea.evaluate(element => {
    element.scrollLeft = 100;
    return element.scrollLeft;
  })).toBeGreaterThan(0);
  await tableScrollArea.evaluate(element => { element.scrollLeft = 0; });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: test.info().outputPath('usage-mobile.png'), fullPage: true });
});

test('empty usage keeps a short state and update time without fabricated charts', async ({ page }) => {
  await fixture(page, true);
  await page.goto('/usage');
  await expect(page.getByText('暂无调用记录', { exact: true })).toBeVisible();
  await expect(page.locator('.usage-footnote')).toContainText('更新于');
  await expect(page.getByRole('img', { name: /每日/ })).toHaveCount(0);
});

test('usage failures offer a manual reload without any model request', async ({ page }) => {
  await fixture(page, false, true);
  await page.goto('/usage');
  await expect(page.getByRole('button', { name: '手动重试查询' })).toBeVisible();
  expect(await page.locator('body').innerText()).not.toContain('ff0cf6b9-e4cd-4d78-8aa4-5b864c2019c6');
});

test('a first visit waits for both lazy code and data before animating the actual page', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  await page.addInitScript(() => {
    const entries: { path: string; heading: string | null }[] = [];
    (window as unknown as { entries: typeof entries }).entries = entries;
    document.addEventListener('animationstart', (event) => {
      if (event.animationName === 'page-enter') entries.push({ path: location.pathname,
        heading: (event.target as Element).querySelector('h1')?.textContent ?? null });
    });
  });
  const entries = () => page.evaluate(() => (window as unknown as { entries: { path: string; heading: string | null }[] }).entries);
  let releaseCode!: () => void; let releaseData!: () => void;
  let codeRequested = false; let dataRequested = false;
  const code = new Promise<void>((resolve) => { releaseCode = resolve; });
  const data = new Promise<void>((resolve) => { releaseData = resolve; });
  await fixture(page);
  await page.route('**/src/usage-page.tsx*', async (route) => { codeRequested = true; await code; await route.continue(); });
  await page.route('**/api/workbench/usage?*', async (route) => { dataRequested = true; await data; await route.fallback(); });
  await page.goto('/projects');
  await expect(page.getByRole('heading', { name: '项目', exact: true })).toBeVisible();
  await page.getByRole('link', { name: '用量统计', exact: true }).click();
  await expect.poll(() => codeRequested).toBe(true);
  await expect(page.locator('.loading, .ant-spin-spinning, .anticon-loading, .anticon-spin')).toHaveCount(0);
  await expect.poll(() => page.getByRole('main').innerText()).toBe('');
  await page.waitForTimeout(250);
  expect((await entries()).filter((entry) => entry.path === '/usage')).toHaveLength(0);
  releaseCode();
  await expect.poll(() => dataRequested).toBe(true);
  await expect(page.locator('.loading, .ant-spin-spinning, .anticon-loading, .anticon-spin')).toHaveCount(0);
  await expect(page.getByText('正在读取数据', { exact: true })).toHaveCount(0);
  await page.waitForTimeout(250);
  await expect(page.locator('.page-transition')).toHaveCount(0);
  expect((await entries()).filter((entry) => entry.path === '/usage')).toHaveLength(0);
  releaseData();
  await expect(page.getByTestId('usage-totals')).toBeVisible();
  await expect.poll(async () => (await entries()).filter((entry) => entry.path === '/usage')).toEqual([{ path: '/usage', heading: '用量统计' }]);
  await page.getByText('按模型', { exact: true }).click();
  await expect(page.getByRole('heading', { name: '模型用量分布' })).toBeVisible();
  expect((await entries()).filter((entry) => entry.path === '/usage')).toHaveLength(1);
  await page.reload();
  await expect(page.getByTestId('usage-totals')).toBeVisible();
  await expect.poll(async () => (await entries()).filter((entry) => entry.path === '/usage')).toEqual([{ path: '/usage', heading: '用量统计' }]);
});

test('route entry is brief, filters do not remount it, and reduced motion disables it', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  await fixture(page);
  await page.goto('/projects');
  await page.getByRole('link', { name: '用量统计', exact: true }).click();
  await expect(page.getByTestId('usage-totals')).toBeVisible();
  const frame = page.locator('.page-transition');
  await expect(frame).toHaveCSS('animation-name', 'page-enter');
  await expect(frame).toHaveCSS('animation-duration', '0.9s');
  const sameFrame = await frame.elementHandle();
  await page.getByText('按模型', { exact: true }).click();
  await expect(page.getByRole('heading', { name: '模型用量分布' })).toBeVisible();
  expect(await frame.evaluate((element, original) => element === original, sameFrame)).toBe(true);
  await page.screenshot({ path: test.info().outputPath('usage-desktop.png'), fullPage: true });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await expect(frame).toHaveCSS('animation-name', 'none');
});
