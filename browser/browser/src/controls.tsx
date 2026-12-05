import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Descriptions, Empty, Form, Input, Modal, Select, Space, Table, Tag } from 'antd';
import NumberSlider from './number-slider';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiError, errorMessage, isWriteUncertain } from './api';
import { useConnection } from './connection';
import { dateLabel, failureLabel, QueryError, Status } from './components';
import { isActiveTask } from './snapshot-refresh';
import type { Approval, ApprovalAction, ControlAction, ExpectedState, ExperimentSpecification, QualityRecovery } from './types';

const controlLabels: Record<ControlAction, string> = { pause: '暂停任务', resume: '恢复任务', cancel: '取消任务' };
const qualityPhases: Record<QualityRecovery['phase'], string> = {
  planner: '规划任务', replanner: '调整计划', reviewer: '核对结果', writer: '整理输出',
  screen: '资料初筛', refine: '资料复筛', write: '综合写作', revise: '修订草稿', check: '结论审稿',
};
const decisionLabels: Record<ApprovalAction, string> = { approve: '批准', reject: '拒绝', modify: '修改参数' };
const approvalLabels = { pending: '待审批', approved: '已批准，未消费', rejected: '已拒绝', expired: '已过期', superseded: '已被新参数取代', consumed: '已消费' };
type Dialog = { expected: ExpectedState } & (
  { kind: 'receipts'; action: 'reconcile' }
  | { kind: 'control'; action: ControlAction }
  | { kind: 'recovery'; action: 'retry'; recovery: QualityRecovery }
  | { kind: 'approval'; action: ApprovalAction | 'view'; approval: Approval }
);
type Values = ExperimentSpecification & { reason: string; model_profile_id?: string };

export default function Controls({ taskId, projectId }: { taskId: string; projectId: string }) {
  const { api, session } = useConnection(); const cache = useQueryClient();
  const [page, setPage] = useState(1);
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false); const mounted = useRef(true);
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState('');
  const [form] = Form.useForm<Values>();
  const [modal, contextHolder] = Modal.useModal();
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const controls = useQuery({ queryKey: ['controls', taskId], queryFn: ({ signal }) => api!.controls(taskId, signal),
    refetchInterval: (query) => query.state.data?.expected && isActiveTask(query.state.data.status) ? 3000 : false });
  const approvals = useQuery({ queryKey: ['approvals', taskId, page], queryFn: ({ signal }) => api!.approvals(taskId, page, signal),
    enabled: !!controls.data?.expected,
    refetchInterval: controls.data?.status === 'awaiting_approval' ? 3000 : false });
  const canSelectModel = dialog?.kind === 'recovery' && !!session?.capabilities.model_management;
  const models = useQuery({ queryKey: ['models'], queryFn: ({ signal }) => api!.models(signal), enabled: canSelectModel });
  const uncertain = isWriteUncertain(error);
  const stale = dialog && (controls.isError || !controls.data?.expected
    || JSON.stringify(dialog.expected) !== JSON.stringify(controls.data.expected)
    || (dialog.kind === 'recovery' && controls.data.recovery?.call_id !== dialog.recovery.call_id)
    || (dialog.kind === 'approval' && dialog.action === 'approve' && Date.parse(dialog.approval.expires_at) <= Date.now()));
  function refresh() {
    void cache.invalidateQueries({ queryKey: ['controls', taskId] });
    void cache.invalidateQueries({ queryKey: ['approvals', taskId] });
    void cache.invalidateQueries({ queryKey: ['overview', projectId, taskId] });
    void cache.invalidateQueries({ queryKey: ['tasks', projectId] });
  }
  function openControl(action: ControlAction) {
    if (inFlight.current || uncertain || !controls.data?.expected || !controls.data.actions.includes(action)) return;
    form.resetFields(); setError(null); setNotice('');
    setDialog({ kind: 'control', action, expected: { ...controls.data.expected } });
  }
  function openRecovery() {
    const state = controls.data;
    if (inFlight.current || uncertain || !state?.expected || !state.recovery) return;
    form.resetFields(); setError(null); setNotice('');
    setDialog({ kind: 'recovery', action: 'retry', recovery: state.recovery, expected: { ...state.expected } });
  }
  function openApproval(approval: Approval, action: ApprovalAction | 'view') {
    if (inFlight.current || uncertain || !controls.data?.expected || (action !== 'view' && !approval.actions.includes(action))) return;
    form.resetFields(); form.setFieldsValue({ ...approval.specification, reason: '' });
    setError(null); setNotice('');
    setDialog({ kind: 'approval', action, approval, expected: { ...controls.data.expected } });
  }
  async function submit(values: Values) {
    if (!api || !dialog || inFlight.current || uncertain || (dialog.kind === 'approval' && dialog.action === 'view')) return;
    if (stale) { setError(new ApiError('workbench_state_stale', 409)); refresh(); return; }
    const pending = dialog;
    inFlight.current = true; setBusy(true); setError(null);
    try {
      if (pending.kind === 'receipts') {
        const receipt = await api.reconcileTask(taskId, pending.expected);
        if (mounted.current && api.connected) {
          setNotice(receipt.status === 'queued' ? '已核实执行记录，任务已重新排队。'
            : '现有执行记录不足以确认结果。请查看任务事件或外部服务记录，补齐回执后可再次核对。');
          setDialog(null); refresh();
        }
        return;
      }
      if (pending.kind === 'recovery') await api.retryQualityCall(taskId, pending.recovery.call_id, pending.expected, values.model_profile_id);
      else if (pending.kind === 'control') await api.controlTask(taskId, pending.action, pending.expected);
      else {
        if (pending.action === 'view') return;
        const original = pending.approval.specification;
        await api.decideApproval(taskId, pending.approval.id, {
          action: pending.action, operation_sha256: pending.approval.operation_sha256,
          reason: values.reason ?? '', expected: pending.expected,
          ...(pending.action === 'modify' ? { specification: {
            ...original, name: values.name, seed: values.seed, epochs: values.epochs,
            batch_size: values.batch_size, learning_rate: values.learning_rate,
            train_samples: values.train_samples, test_samples: values.test_samples,
          } } : {}),
        });
      }
      if (!mounted.current || !api.connected) return;
      setNotice(pending.kind === 'approval'
        ? pending.action === 'reject' ? '审批已拒绝，任务仍等待处理；可修改参数或取消任务。'
          : pending.action === 'modify' ? '已创建新计划版本并暂停。单独恢复后会重新验证代码和审批，既有预算用量不会清零。'
            : '审批已批准，任务保持暂停；需单独恢复，批准本身不会开始训练。'
        : pending.kind === 'recovery' ? '已授权重试，原任务已重新排队。'
          : pending.action === 'resume' ? '恢复请求已保存，任务可能继续产生 API 费用，请留意执行状态。'
          : pending.action === 'pause' ? '暂停请求已保存。正在执行的单元可能先收尾，不代表立即停止或免除已产生费用。'
            : '取消请求已保存。正在执行的单元可能先收尾，已产生费用不能撤销。');
      setDialog(null); refresh();
    } catch (failure) {
      if (mounted.current && api.connected) {
        setError(failure);
        if (pending.kind === 'recovery' && failure instanceof ApiError && failure.code === 'model_connection_unreachable') return;
        setDialog(null); refresh();
      }
    } finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  }
  async function inspect() {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true);
    try {
      const state = await controls.refetch(); const review = await approvals.refetch();
      if (state.isError || review.isError || !api?.connected || !mounted.current) return;
      modal.confirm({ title: '确认已核查当前任务及审批状态？',
        content: '解除操作锁只允许你重新选择操作，不会重复发送上一笔请求。请核对当前任务、状态和审批决定；有疑问时保持锁定。',
        okText: '已核查，解除操作锁', cancelText: '保持锁定',
        onOk: () => { if (mounted.current && api.connected) { setError(null); refresh(); } } });
    } finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  }
  return <section className="control-section">
    {contextHolder}
    <div className="section-heading"><h2>任务控制与审批</h2><Button onClick={refresh}>刷新控制状态</Button></div>
    {notice && <Alert type="success" showIcon title={notice} />}
    {error !== null && !dialog && <Alert type="error" showIcon title={errorMessage(error)}
      description={uncertain ? '写入结果未确认，已锁定变更操作。请核查最新任务及审批记录后手动解锁；不会自动重发。' : '未自动重试，请刷新后重新选择操作。'}
      action={uncertain ? <Button disabled={busy} aria-busy={busy} onClick={() => void inspect()}>核查并解锁</Button> : undefined} />}
    {controls.isPending ? null : controls.isError ? <QueryError error={controls.error} retry={refresh} />
      : !controls.data.expected ? <>
        <div data-testid="task-status"><Status value={controls.data.status} /></div>
        <Alert type="info" title="此历史任务仅支持查看。" />
      </> : <>
        <Space wrap><span data-testid="task-status"><Status value={controls.data.status} /></span>
          {(['pause', 'resume', 'cancel'] as const).map((action) => <Button key={action} danger={action === 'cancel'}
            disabled={busy || uncertain || !controls.data.actions.includes(action)}
            onClick={() => openControl(action)}>{controlLabels[action]}</Button>)}
        </Space>
        {controls.data.status === 'recovery_required' && (controls.data.recovery
          ? <Alert className="snapshot-note" type="warning" showIcon
              title={`模型调用结果待核对 · ${qualityPhases[controls.data.recovery.phase]}`}
              description={controls.data.recovery.can_retry
                ? '系统没有收到可用的模型结果。你可以核对供应商记录，再决定是否重试。'
                : '剩余预算不足以重试当前步骤。可查看已有执行记录或取消任务。'}
              action={<Button type="primary" disabled={busy || uncertain} onClick={openRecovery}>审查并继续任务</Button>} />
          : <Alert className="snapshot-note" type="warning" showIcon
              title="执行结果待核对" description="可以检查已保存的执行回执，确认完成后从检查点继续。"
              action={<Button disabled={busy || uncertain} onClick={() => {
                if (controls.data?.expected) setDialog({ kind: 'receipts', action: 'reconcile', expected: { ...controls.data.expected } });
              }}>审查执行记录</Button>} />)}
        {approvals.isPending ? null : approvals.isError ? <QueryError error={approvals.error} retry={() => void approvals.refetch()} />
          : <Table<Approval> className="approval-table" rowKey="id" dataSource={approvals.data.items} scroll={{ x: 800 }} size="small"
            locale={{ emptyText: <Empty description="暂无人工审批记录。" /> }} columns={[
              { title: '审批', render: (_, _item, index) => `执行参数确认 ${(page - 1) * 20 + index + 1}` },
              { title: '计划版本', dataIndex: 'plan_version', width: 100 },
              { title: '状态', dataIndex: 'status', width: 170, render: (value: Approval['status']) => <Tag>{approvalLabels[value]}</Tag> },
              { title: '过期时间', dataIndex: 'expires_at', width: 200, render: dateLabel },
              { title: '操作', width: 250, render: (_, item) => <Space wrap>
                <Button size="small" onClick={() => openApproval(item, item.actions[0] ?? 'view')}
                  disabled={busy || uncertain}>{item.actions.length ? '审阅与决定' : '查看审批详情'}</Button>
              </Space> },
            ]} pagination={{ current: page, pageSize: 20, total: approvals.data.total, showSizeChanger: false, onChange: setPage }} />}
      </>}
    <Modal open={!!dialog} title={dialog?.kind === 'control' ? `确认${controlLabels[dialog.action]}？` : dialog?.kind === 'recovery' ? '审查并继续任务' : dialog?.kind === 'receipts' ? '审查执行记录' : '审阅实验审批'}
      width={720} footer={null} mask={{ closable: false }} closable={!busy} keyboard={!busy}
      styles={{ body: { maxHeight: '70dvh', overflowY: 'auto' } }}
      onCancel={() => { if (!busy) { setDialog(null); setError(null); } }}>
      {dialog && <>
        {stale && <Alert type="warning" title="状态或有效期已变化，请关闭窗口并刷新后重新审阅。" />}
        {dialog.kind === 'receipts' ? <p>将核对检查点 {dialog.expected.checkpoint_sequence} 和已保存的执行回执。核验通过后，原任务会继续执行，后续步骤可能产生费用。</p> : dialog.kind === 'recovery' ? <>
          {error !== null && <Alert type="error" showIcon title={errorMessage(error)} />}
          <Alert type="warning" showIcon title="重新调用模型可能重复计费"
            description="确认后将从保存的检查点重新执行下方步骤，并在通过后继续任务。现有任务、已有结果和已记录的用量会保留。" />
          <Descriptions size="small" bordered column={{ xs: 1, sm: 2 }} items={[
            { key: 'cause', label: '上次调用', children: dialog.recovery.model_error
              ? failureLabel(dialog.recovery.model_error) : '未收到可用的模型结果，具体原因未记录' },
            { key: 'phase', label: '重跑步骤', children: qualityPhases[dialog.recovery.phase] },
            { key: 'checkpoint', label: '检查点', children: dialog.recovery.checkpoint_sequence },
            { key: 'completed', label: '已保存成果', children: `${dialog.recovery.completed_steps} 个研究步骤${dialog.recovery.has_draft ? '和报告草稿' : ''}` },
            { key: 'budget', label: '剩余预算', children: `${dialog.recovery.remaining_model_calls} 次模型调用，${dialog.recovery.remaining_tokens.toLocaleString('zh-CN')} Tokens，${dialog.recovery.remaining_seconds} 秒` },
          ]} />
        </> : dialog.kind === 'control' ? <Alert type={dialog.action === 'resume' ? 'warning' : 'info'} showIcon
          title={dialog.action === 'resume' ? '恢复后可能产生 LLM、检索等 API 费用及本地训练记录。'
            : dialog.action === 'pause' ? '暂停是协作式请求，当前单元可能继续收尾。'
              : '取消不能在工作台撤销；当前单元可能继续收尾，已产生费用不能退回。'} /> : <>
          <Alert type="warning" showIcon title="历史执行参数"
            description="计算量按训练轮数、样本数和模型数估算，不代表金额。批准后仍需恢复任务；修改配置会使相关代码、实验和后续结果失效。" />
          <Descriptions size="small" bordered column={2} items={[
            { key: 'version', label: '计划版本', children: dialog.approval.plan_version },
            { key: 'cost', label: '当前计算量单位', children: dialog.approval.cost_units.toLocaleString('zh-CN') },
            { key: 'status', label: '审批状态', children: approvalLabels[dialog.approval.status] },
            { key: 'expiry', label: '有效期至', children: dateLabel(dialog.approval.expires_at) },
          ]} />
          <p>审批说明：{dialog.approval.reason || '未填写'}</p>
          <details><summary>原实验参数与共享预算上限</summary><pre className="plain-output">{JSON.stringify({ specification: dialog.approval.specification, budget_limits: dialog.approval.budget_limits }, null, 2)}</pre></details>
          <Space wrap className="approval-options">{dialog.approval.actions.map((action) => <Button key={action}
            type={dialog.action === action ? 'primary' : 'default'} danger={action === 'reject'} disabled={busy || !!stale}
            onClick={() => setDialog({ ...dialog, action })}>{decisionLabels[action]}</Button>)}</Space>
        </>}
        <Form form={form} layout="vertical" disabled={busy} onFinish={(values) => void submit(values)}>
          {canSelectModel && dialog.kind === 'recovery' && <>
            <Form.Item name="model_profile_id" label="继续任务使用的模型" extra="当前连接不可用时，可在「模型管理」添加连接，再回到这里选择。">
              <Select allowClear placeholder={dialog.recovery.model_profile_name ?? '沿用原任务的模型'} options={
                models.data?.items.filter(model => model.enabled).map(model => ({ value: model.id, label: model.name + ' · ' + model.model }))
              } />
            </Form.Item>
            {models.isError && <QueryError error={models.error} retry={() => void models.refetch()} />}
          </>}
          {dialog.kind === 'approval' && <>
            {dialog.action === 'modify' && <div className="budget-grid">
              <Form.Item name="name" label="实验名称" rules={[{ required: true, pattern: /^[A-Za-z0-9][A-Za-z0-9._ -]{0,199}$/ }]}><Input maxLength={200} /></Form.Item>
              <Form.Item name="seed" label="随机种子" rules={[{ required: true }]}><NumberSlider min={0} max={4294967295} /></Form.Item>
              <Form.Item name="epochs" label="训练轮数" rules={[{ required: true }]}><NumberSlider min={1} max={10} /></Form.Item>
              <Form.Item name="batch_size" label="批量大小" rules={[{ required: true }]}><NumberSlider min={8} max={256} /></Form.Item>
              <Form.Item name="learning_rate" label="学习率" rules={[{ required: true }, { type: 'number', min: 0.000000001, max: 1 }]}><NumberSlider min={0.000000001} max={1} step={0.000000001} precision={9} /></Form.Item>
              <Form.Item name="train_samples" label="训练样本数" rules={[{ required: true }]}><NumberSlider min={128} max={60000} /></Form.Item>
              <Form.Item name="test_samples" label="测试样本数" rules={[{ required: true }]}><NumberSlider min={128} max={10000} /></Form.Item>
            </div>}
            {dialog.action === 'modify' && <Form.Item noStyle shouldUpdate>
              {({ getFieldValue }) => <Alert type="info" title={`修改后计算量单位：${
                Number.isFinite(getFieldValue('epochs') * getFieldValue('train_samples'))
                  ? (getFieldValue('epochs') * getFieldValue('train_samples') * 2).toLocaleString('zh-CN') : '待填写'
              }（原 ${dialog.approval.cost_units.toLocaleString('zh-CN')}）`}
                description="数据集 MNIST、模型顺序 MLP/CNN、主指标和 CPU 设备不变；共享预算上限不会扩大，用量不会清零。" />}
            </Form.Item>}
            <Form.Item name="reason" label="决定理由（可选，不要填写密钥）" rules={[{ max: 2000 }]}><Input.TextArea rows={2} maxLength={2000} /></Form.Item>
          </>}
          <Space wrap><Button type="primary" danger={dialog.action === 'cancel' || dialog.action === 'reject'} htmlType="submit" loading={busy} disabled={!!stale || uncertain || dialog.action === 'view' || (dialog.kind === 'recovery' && !dialog.recovery.can_retry)}>
            {dialog.kind === 'receipts' ? '核对回执并继续' : dialog.kind === 'recovery' ? '授权重新执行并继续' : dialog.kind === 'control' ? `确认${controlLabels[dialog.action]}` : dialog.action === 'modify' ? '确认修改并暂停' : dialog.action === 'approve' ? '确认批准并暂停' : dialog.action === 'view' ? '仅查看' : '确认拒绝'}
          </Button><Button disabled={busy} onClick={() => { setDialog(null); refresh(); }}>关闭并刷新</Button></Space>
        </Form>
      </>}
    </Modal>
  </section>;
}
