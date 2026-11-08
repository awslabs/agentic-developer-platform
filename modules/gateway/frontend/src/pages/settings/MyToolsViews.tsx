import { Link } from 'react-router-dom';

export default function MyToolsViews({ active }: { active: 'tools' | 'activity' }) {
  return <nav className="my-tools-views" aria-label="My Tools views">
    <Link to="/settings/tools" aria-current={active === 'tools' ? 'page' : undefined}>Tools</Link>
    <Link to="/settings/tools?tab=activity" aria-current={active === 'activity' ? 'page' : undefined}>Activity</Link>
  </nav>;
}
