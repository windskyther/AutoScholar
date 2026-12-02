import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { Alert, Breadcrumb, Button, Descriptions, Empty, Input, Select, Space, Tag } from 'antd';
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { ApiError } from './api';
import { useConnection } from './connection';
import { dateLabel, Metric, PageHeading, QueryError, Status, statusLabels } from './components';
import type { Task, TaskStatus } from './types';
import Documents from './documents';
import { useSubmission } from './task-submission';
import Events from './events';
import Controls from './controls';
import Resources from './resources';
import DeleteProject from './delete-project';
import DeleteTask from './delete-task';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import ExportMarkdown from './export-markdown';
import { usePageReady } from './page-transition';
import { readResearchEntry } from './research-entry';
import { ACTIVE_TASK_REFRESH_MS, DOCUMENT_PROCESSING_REFRESH_MS, isActiveTask, SNAPSHOT_REFRESH_MS } from './snapshot-refresh';
import WorkbenchTable from './workbench-table';
import TaskConnections from './task-connections';

function failureLabel(code: string | null | undefined): string {
  const labels: Record<string, string> = {
    llm_timeout: '模型服务响应超时',
    llm_unavailable: '模型服务连接失败',
    llm_rate_limited: '模型服务限流',
    llm_invalid_tool_call: '模型返回的工具参数未通过校验',
    tavily_unavailable: 'Tavily 检索连接失败或超时',
    tavily_authentication_failed: 'Tavily 密钥验证失败',
    tavily_upstream_error: 'Tavily 检索服务暂时不可用',
    operation_uncertain: '上一次调用结果待核对，后续步骤已停止',
    dependency_failed: '前置步骤未完成，本步骤未执行',
    knowledge_base_not_ready: '没有可用的项目 PDF',
    source_quote_unverified: '原文引用未通过来源核验',
    research_quality_unverified: '资料审查未通过，请核对筛选记录和草稿',
    project_evidence_revoked: '采用的项目证据已被移除或来源改变，请核对后重新提交',
    project_evidence_expired: '采用的资料已超过复核期限，请重新提交研究以核验来源',
    external_result_uncertain: '有调用结果待核对',
  };
  return code ? (labels[code] ?? '执行失败，请查看任务记录') : '—';
}

export function ProjectPage() {
  const projectId = useParams().projectId!;
  const { api, session } = useConnection();
  const { openProject, pending } = useSubmission();
  const navigate = useNavigate();
  const location = useLocation();
  const entry = readResearchEntry(location.search);
  const kind = entry === 'evidence' ? undefined : entry;
  const documentEntry = kind === 'document_analysis';
  const canCreate = !!((session?.capabilities.llm_configured || session?.capabilities.model_management) && session.capabilities.budget_limits);
  const handledEntry = useRef<string | null>(null);
  const [page, setPage] = useState(1);
  const [status, setStatus] = useState<TaskStatus | undefined>();
  const [search, setSearch] = useState('');
  const project = useQuery({ queryKey: ['project', projectId], queryFn: ({ signal }) => api!.project(projectId, signal) });
  const tasks = useQuery({ queryKey: ['tasks', projectId, page, status, search],
    queryFn: ({ signal }) => api!.tasks(projectId, page, status, search, signal), enabled: project.isSuccess,
    refetchInterval: query => query.state.data?.items.some(task => isActiveTask(task.status) || task.goal_tokens?.active) ? ACTIVE_TASK_REFRESH_MS : SNAPSHOT_REFRESH_MS });
  const documents = useQuery({ queryKey: ['documents', projectId, 'readiness'],
    queryFn: ({ signal }) => api!.documentReadiness(projectId, signal), enabled: documentEntry && project.isSuccess,
    refetchInterval: query => query.state.data?.processing ? DOCUMENT_PROCESSING_REFRESH_MS : SNAPSHOT_REFRESH_MS });
  const pageReady = !project.isPending && (!project.isSuccess || !tasks.isPending);
  usePageReady(pageReady);
  const openSelectedResearch = useCallback(() => {
    if (!kind || !project.data || pending || !canCreate) return;
    openProject(project.data, kind);
    const search = new URLSearchParams(location.search);
    search.delete('research');
    void navigate({ pathname: location.pathname, search: search.toString() }, { replace: true });
  }, [kind, project.data, pending, canCreate, openProject, location.pathname, location.search, navigate]);
  useEffect(() => {
    if (!kind || handledEntry.current === location.key) return;
    if (pending) {
      // Do not replay a blocked shortcut when the original submission clears its pending flag.
      handledEntry.current = location.key;
      return;
    }
    if (!project.data || !pageReady) return;
    if (documentEntry) {
      if (documents.isPending || documents.isFetching) return;
      if (!documents.isSuccess || !documents.data.ready || !canCreate) {
        const frame = requestAnimationFrame(() => {
          handledEntry.current = location.key;
          document.getElementById('project-pdfs')?.scrollIntoView({ block: 'start' });
        });
        return () => cancelAnimationFrame(frame);
      }
    } else if (!canCreate) return;
    handledEntry.current = location.key;
    openSelectedResearch();
  }, [kind, project.data, pageReady, pending, location.key, documentEntry, documents.isPending,
    documents.isFetching, documents.isSuccess, documents.data, canCreate, openSelectedResearch]);
  if (project.isPending) return null;
  if (project.isError) return <QueryError error={project.error} retry={() => void project.refetch()} />;
  return <>
    <Breadcrumb items={[{ title: <Link to="/projects">项目</Link> }, { title: project.data.name }]} />
    <PageHeading title={project.data.name} subtitle={project.data.description || undefined} />
    <div className="section-heading"><h2>研究任务</h2><Space>
      {session?.capabilities.project_evidence && <Link to={`/projects/${encodeURIComponent(projectId)}/evidence`}><Button>项目证据库</Button></Link>}
      <DeleteProject project={project.data} /><Button type="primary"
      disabled={!canCreate} onClick={() => openProject(project.data)}>创建研究任务</Button></Space></div>
    {!session?.capabilities.llm_configured && !session?.capabilities.model_management && <Alert type="warning" title="研究服务尚未配置，暂时无法创建任务。" />}
    {!session?.capabilities.budget_limits && <Alert type="warning" title="暂时无法读取任务配置，请稍后刷新。" />}
    <Space className="table-toolbar" role="group" aria-label="研究任务筛选" size={10} wrap>
      <Input.Search placeholder="搜索研究目标" aria-label="搜索研究目标" allowClear maxLength={200}
        onSearch={(value) => { setSearch(value.trim()); setPage(1); }} style={{ width: 280 }} />
      <Select<TaskStatus> placeholder="全部状态" aria-label="任务状态" allowClear style={{ width: 170 }} value={status}
        options={Object.entries(statusLabels).map(([value, label]) => ({ value: value as TaskStatus, label }))}
        onChange={(value) => { setStatus(value); setPage(1); }} />
    </Space>
    {tasks.isPending ? null : !tasks.data ? <QueryError error={tasks.error} retry={() => void tasks.refetch()} />
      : <WorkbenchTable<Task> rowKey="task_id" dataSource={tasks.data.items} scroll={{ x: 850 }}
        emptyMessage="没有符合条件的研究任务。" columns={[
          { title: '研究目标', dataIndex: 'objective', className: 'table-primary', ellipsis: true, render: (value: string, item) => {
            const path = `/projects/${encodeURIComponent(projectId)}/tasks/${encodeURIComponent(item.task_id)}`;
            return <>
              <Link className="table-task-objective" to={path} title={value}>{value}</Link>
              {session?.capabilities.task_links && <div className="table-task-actions">
                <Button type="link" size="small" onClick={() => void navigate(path, { state: { taskAction: 'reference' } })}>关联任务</Button>
                {item.mode === 'autonomous' && <Button type="link" size="small"
                  disabled={isActiveTask(item.status) || item.goal_tokens?.active || !canCreate || pending}
                  onClick={() => void navigate(path, { state: { taskAction: 'append' } })}>追加任务</Button>}
              </div>}
            </>;
          } },
          { title: '模式', dataIndex: 'mode', width: 120 },
          { title: '状态', dataIndex: 'status', width: 140, render: (value: TaskStatus) => <Status value={value} /> },
          { title: '输入 Tokens', width: 100, align: 'right', render: (_, item) => (item.goal_tokens?.input_tokens ?? item.metrics.input_tokens)?.toLocaleString('zh-CN') ?? '—' },
          { title: '输出 Tokens', width: 100, align: 'right', render: (_, item) => (item.goal_tokens?.output_tokens ?? item.metrics.output_tokens)?.toLocaleString('zh-CN') ?? '—' },
          { title: '更新时间', dataIndex: 'updated_at', className: 'table-secondary', width: 210, render: dateLabel },
          { title: '操作', width: 120, render: (_, item) => <DeleteTask task={item} projectId={projectId} onDeleted={() => setPage(1)} /> },
        ]} pagination={{ current: page, pageSize: 20, total: tasks.data.total, onChange: setPage }} />}
    <Documents projectId={projectId} analysisAction={documentEntry && <Button type="primary"
      disabled={!canCreate || pending || !documents.isSuccess || !documents.data.ready} onClick={openSelectedResearch}>继续文档分析</Button>}
      analysisNotice={documentEntry && (documents.isError ? <QueryError error={documents.error} retry={() => void documents.refetch()} />
        : documents.isSuccess && !documents.data.ready && <Alert type="info" title="暂无已就绪 PDF" />)} />
  </>;
}

const ResearchQuality = lazy(() => import('./research-quality'));
const EvidenceReuse = lazy(() => import('./evidence-reuse'));
const stageLabels: Record<string, string> = { evidence: '查找项目证据', planner: '规划任务', executor: '收集资料', quality: '资料精筛与审稿',
  reviewer: '完成核对', replanner: '调整计划', writer: '整理输出' };
export function TaskPage() {
  const { projectId, taskId } = useParams();
  const { api, session } = useConnection();
  const [page, setPage] = useState(1);
  const query = useQuery({ queryKey: ['overview', projectId, taskId, page],
    queryFn: async ({ signal }) => {
      const value = await api!.overview(taskId!, page, signal);
      if (value.task.project_id !== projectId) throw new ApiError('workbench_task_not_found', 404);
      return value;
    },
    refetchInterval: ({ state }) => {
      if (state.error instanceof ApiError && state.error.status === 404) return false;
      const status = state.data?.execution?.status ?? state.data?.task.status;
      return state.data?.task.goal_tokens?.active || (status && isActiveTask(status))
        ? ACTIVE_TASK_REFRESH_MS : SNAPSHOT_REFRESH_MS;
    } });
  usePageReady(!query.isPending);
  if (query.isPending) return null;
  if (!query.data || (query.error instanceof ApiError && query.error.status === 404)) {
    return <QueryError error={query.error} retry={() => void query.refetch()} />;
  }
  const data = query.data;
  const usage = data.execution?.budget_used ?? data.task.metrics;
  const limits = data.execution?.budget_limits;
  return <>
    <Breadcrumb items={[{ title: <Link to="/projects">项目</Link> },
      { title: <Link to={`/projects/${encodeURIComponent(projectId!)}`}>项目任务</Link> }, { title: '任务详情' }]} />
    <PageHeading title="任务详情" subtitle={data.task.objective} />
    {data.execution?.error_code === 'external_result_uncertain' && <Alert type="warning" showIcon
      title={`${failureLabel(data.execution.cause_error_code ?? data.execution.error_code)}，任务已停止`}
      description="请求可能已经到达外部服务，实际结果和用量需要核对。系统不会自动重发；请先检查已有记录，避免重复提交。" />}
    {session?.capabilities.task_controls
      ? <Controls key={`controls:${taskId}`} taskId={taskId!} projectId={projectId!} />
      : <div data-testid="task-status"><Status value={data.execution?.status ?? data.task.status} /></div>}
    {session?.capabilities.task_links && <TaskConnections key={taskId} projectId={projectId!} task={data.task} />}
    <div className="metrics-grid">
      <Metric label="模型调用" value={usage.model_calls ?? 0} limit={limits?.model_calls} />
      <Metric label={data.task.goal_tokens ? '累计输入 Tokens' : '输入 Tokens'} value={data.task.goal_tokens?.input_tokens ?? usage.input_tokens ?? data.task.metrics.input_tokens} />
      <Metric label={data.task.goal_tokens ? '累计输出 Tokens' : '输出 Tokens'} value={data.task.goal_tokens?.output_tokens ?? usage.output_tokens ?? data.task.metrics.output_tokens} />
      <Metric label="检索调用" value={usage.search_queries ?? 0} limit={limits?.search_queries} />
      <Metric label="训练次数" value={usage.training_runs ?? 0} limit={limits?.training_runs} />
    </div>
    <Descriptions bordered size="small" column={{ xs: 1, sm: 2, lg: 3 }} items={[
      ...(data.execution?.stage === 'done' ? [] : [{ key: 'stage', label: '执行阶段', children: stageLabels[data.execution?.stage ?? ''] ?? '暂无执行信息' }]),
      ...(data.execution?.research_depth ? [{ key: 'depth', label: '研究深度', children: {
        quick: '快速', standard: '标准', deep: '深入',
      }[data.execution.research_depth] }] : []),
      ...(data.execution?.model_profile_name ? [{ key: 'model', label: '使用模型', children: `${data.execution.model_profile_name} · ${data.execution.model_name}` }] : []),
      { key: 'plan', label: '计划版本', children: data.current_plan?.version ?? '尚未生成' },
      { key: 'cost', label: '金额', children: '暂不可估算' },
      { key: 'evidence', label: '证据', children: data.resources.evidence },
      { key: 'experiments', label: '实验', children: data.resources.experiments },
      { key: 'artifacts', label: '产物', children: data.resources.artifacts },
    ]} />
    {data.execution?.pending_call_count ? <Alert type="warning" showIcon title={`有 ${data.execution.pending_call_count} 个未完成调用，需要检查，不会自动重放。`} /> : null}
    <h2>当前计划</h2>
    {data.current_plan ? <ol className="plan-list">{data.current_plan.plan.steps.map((step, index) =>
      <li key={step.id}><Tag>{step.type}</Tag><strong>步骤 {index + 1}</strong><p>{step.description}</p>
        <span>依赖：{step.dependencies.map((id) => {
          const dependency = data.current_plan!.plan.steps.findIndex((item) => item.id === id);
          return dependency >= 0 ? `步骤 ${dependency + 1}` : '其他步骤';
        }).join('、') || '无'}</span></li>)}
    </ol> : <Empty description="尚未生成结构化计划。" />}
    <h2>子任务与历史尝试</h2>
    <WorkbenchTable<Task> rowKey="task_id" dataSource={data.children.items} scroll={{ x: 700 }} size="small" columns={[
      { title: '执行记录', render: (_, _item, index) => `第 ${(page - 1) * 20 + index + 1} 项` },
      { title: '模式', dataIndex: 'mode', width: 120 },
      { title: '状态', dataIndex: 'status', width: 140, render: (value: TaskStatus) => <Status value={value} /> },
      { title: '原因', dataIndex: 'error_code', render: (value: string | null) => failureLabel(value) },
      { title: '创建时间', dataIndex: 'created_at', width: 210, render: dateLabel },
    ]} pagination={{ current: page, pageSize: 20, total: data.children.total, onChange: setPage }} />
    <div className="section-heading"><h2>任务输出</h2><ExportMarkdown key={`export:${taskId}`} taskId={taskId!}
      objective={data.task.objective} available={!!data.answer} /></div>
    {data.report_task_id && <p>当前显示最新综合报告 · <Link
      to={`/projects/${encodeURIComponent(projectId!)}/tasks/${encodeURIComponent(data.report_task_id)}`}>
      查看该轮记录
    </Link></p>}
    {data.answer_truncated && <Alert type="warning" title="输出超过大小上限，下方仅展示部分内容。" />}
    {data.answer ? <article className="task-report">
      <Markdown remarkPlugins={[remarkGfm]} skipHtml components={{
        img: ({ alt }) => <span>{alt}</span>,
        a: ({ href, children }) => href && /^https?:\/\//i.test(href)
          ? <a href={href} target="_blank" rel="noreferrer">{children}</a> : <>{children}</>,
        table: ({ children }) => <div className="report-table"><table>{children}</table></div>,
      }}>{data.answer}</Markdown>
    </article> : <Empty description="任务尚未产生最终输出。" />}
    {session?.capabilities.project_evidence && <Suspense fallback={null}>
      <EvidenceReuse taskId={taskId!} projectId={projectId!} running={['queued', 'running'].includes(data.execution?.status ?? data.task.status)} />
    </Suspense>}
    {session?.capabilities.research_quality && data.execution?.research_depth !== 'quick' && <Suspense fallback={null}>
      <ResearchQuality taskId={taskId!} running={['queued', 'running'].includes(data.execution?.status ?? data.task.status)} />
    </Suspense>}
    {session?.capabilities.task_streaming && <Events key={`events:${taskId}`} taskId={taskId!} projectId={projectId!} />}
    {session?.capabilities.resource_browser && <Resources key={`resources:${taskId}`} taskId={taskId!} />}
  </>;
}
