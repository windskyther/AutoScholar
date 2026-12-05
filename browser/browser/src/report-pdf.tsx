import { useRef, useState } from 'react';
import { Alert, Button, Space } from 'antd';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { errorMessage } from './api';
import { useConnection } from './connection';
import { QueryError } from './components';

export default function ReportPDF({ taskId }: { taskId: string }) {
  const { api } = useConnection();
  const cache = useQueryClient();
  const picker = useRef<HTMLInputElement>(null);
  const [previous, setPrevious] = useState<string | null>(null);
  const key = ['report-pdf', taskId];
  const status = useQuery({ queryKey: key, queryFn: ({ signal }) => api!.reportPDFStatus(taskId, signal), refetchInterval: 15000 });
  const upload = useMutation({ mutationFn: (file: File) => api!.uploadReportPDF(taskId, file, previous),
    onSuccess: receipt => cache.setQueryData(key, receipt),
    onError: () => { void status.refetch(); } });
  const download = useMutation({ mutationFn: async () => {
    const url = URL.createObjectURL(await api!.downloadReport(taskId, 'pdf'));
    const link = document.createElement('a');
    link.href = url; link.download = 'report.pdf'; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } });
  return <section aria-label="论文 PDF"><h3>论文 PDF</h3>
    <Space wrap>
      {status.data?.sha256 && <Button loading={download.isPending} onClick={() => download.mutate()}>下载论文 PDF</Button>}
      <Button disabled={!status.isSuccess || upload.isPending} onClick={() => {
        setPrevious(status.data?.sha256 ?? null); picker.current?.click();
      }}>{status.data?.sha256 ? '替换论文 PDF' : '上传论文 PDF'}</Button>
      <input hidden ref={picker} type="file" accept=".pdf,application/pdf" onChange={event => {
        const file = event.target.files?.[0]; event.target.value = ''; if (file) upload.mutate(file);
      }} />
    </Space>
    {status.isError && <QueryError error={status.error} retry={() => void status.refetch()} />}
    {(upload.isError || download.isError) && <Alert type="error" title={errorMessage(upload.error ?? download.error)} />}
  </section>;
}
