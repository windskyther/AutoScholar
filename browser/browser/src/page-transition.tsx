import { useLocation } from 'react-router-dom';
import { PageHeading } from './components';

export default function PendingPage() {
  const { pathname } = useLocation();
  const titles: Record<string, string> = {
    '/': 'AutoScholar', '/models': '模型管理', '/projects': '项目', '/usage': '用量统计', '/settings': '设置',
  };
  const title = titles[pathname] ?? (pathname.includes('/tasks/') ? '任务详情'
    : pathname.endsWith('/evidence') ? '项目证据库' : '项目详情');
  return <section aria-busy="true"><PageHeading title={title} /></section>;
}
