import { Alert, Button, Space } from 'antd';
import type { ReactNode } from 'react';
import { errorMessage } from './api';
import type { TaskStatus } from './types';

export const statusLabels: Record<TaskStatus, string> = {
  running: '运行中', succeeded: '已完成', partial: '部分完成', failed: '失败',
  budget_exceeded: '预算耗尽', queued: '已排队', pause_requested: '暂停请求中', paused: '已暂停',
  awaiting_approval: '等待审批', cancel_requested: '取消请求中', cancelled: '已取消',
  recovery_required: '需要人工检查',
};
type StatusTone = 'neutral' | 'success' | 'info' | 'warning' | 'danger';
const taskStatusTones: Partial<Record<TaskStatus, StatusTone>> = {
  succeeded: 'success', running: 'info', partial: 'warning', awaiting_approval: 'warning',
  failed: 'danger', budget_exceeded: 'danger', recovery_required: 'danger',
};

export function StatusBadge({ tone = 'neutral', children }: { tone?: StatusTone; children: ReactNode }) {
  return <span className="status-badge" data-tone={tone}>{children}</span>;
}
export function Status({ value }: { value: TaskStatus }) {
  return <StatusBadge tone={taskStatusTones[value]}>{statusLabels[value] ?? value}</StatusBadge>;
}
export function failureLabel(code: string | null | undefined): string {
  const labels: Record<string, string> = {
    llm_connect_timeout: '连接模型服务超时，请检查网络或选择其他模型连接',
    llm_authentication_failed: '模型服务拒绝了当前密钥',
    llm_upstream_error: '模型服务返回错误',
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

export function QueryError({ error, retry }: { error: unknown; retry: () => void }) {
  return <Alert type="error" showIcon title={errorMessage(error)}
    action={<Button onClick={retry}>手动重试查询</Button>} />;
}
export function PageHeading({ title, subtitle }: { title: string; subtitle?: string }) {
  return <div className="page-heading"><h1>{title}</h1>{subtitle && <p>{subtitle}</p>}</div>;
}
export function Metric({ label, value, limit }: { label: string; value: number | undefined; limit?: number }) {
  return <div className="metric"><span>{label}</span><Space align="baseline">
    <strong>{value?.toLocaleString('zh-CN') ?? '—'}</strong>{limit !== undefined && <span>/ {limit.toLocaleString('zh-CN')}</span>}
  </Space></div>;
}
export function dateLabel(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? '时间未知' : date.toLocaleString('zh-CN');
}
