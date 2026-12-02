import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { getProduct, getProjectBudget, type ProjectBudget } from '@/services/products';

/** Informational only: every question still passes native admission and retrieval checks. */
export function ProductChatContext({ productId, projectId }: { productId: string; projectId: string | null }) {
  const [name, setName] = useState('Product');
  const [budget, setBudget] = useState<ProjectBudget | null>(null);
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    let current = true;
    let revision = 0;
    setName('Product');
    setBudget(null);
    setLoading(true);
    if (!projectId) { setLoading(false); return; }
    void getProduct(productId, projectId).then(profile => {
      if (current && profile.product_id === productId && profile.project_id === projectId) setName(profile.product.name);
    }).catch(() => undefined);
    const refresh = () => {
      const requestRevision = ++revision;
      const latest = () => current && requestRevision === revision;
      void getProjectBudget(projectId).then(result => {
        if (latest()) setBudget(result.product_id === productId && result.project_id === projectId ? result : null);
      }).catch(() => { if (latest()) setBudget(null); }).finally(() => { if (latest()) setLoading(false); });
    };
    refresh();
    window.addEventListener('focus', refresh);
    return () => { current = false; window.removeEventListener('focus', refresh); };
  }, [productId, projectId]);
  const knowledgePath = projectId
    ? `/products/${encodeURIComponent(productId)}/projects/${encodeURIComponent(projectId)}/knowledge?view=sources`
    : `/products/${encodeURIComponent(productId)}`;
  let status = 'Accounting status could not be checked. Knowledge search may be unavailable.';
  if (!projectId) status = 'Select a Project to use Product knowledge in Chat.';
  else if (loading) status = 'Checking Project accounting…';
  else if (budget?.accounting_status === 'unavailable') status = 'Knowledge search is paused: Project spending could not be verified. Ask a platform administrator to reconcile accounting.';
  else if (budget?.accounting_status === 'pending') status = 'Project accounting is pending. Knowledge search may be unavailable until it settles.';
  else if (budget?.accounting_status === 'current') status = budget.available_usd !== null && Number(budget.available_usd) <= 0
    ? 'The Project budget has no available allowance. Ask the Project owner to review the budget.'
    : 'Answers can use indexed Product sources. Each answer shows its evidence and any coverage gaps.';
  return (
    <section aria-label="Product knowledge context" className="px-4 py-3 border-b border-gray-200 dark:border-gray-700 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium text-gray-900 dark:text-white">{name}{budget?.project_name ? ` · ${budget.project_name}` : ''}</span>
        <Link className="text-primary-600 dark:text-primary-400 underline" to={knowledgePath}>
          {projectId ? 'Knowledge sources & indexing dates' : 'Choose Project'}
        </Link>
      </div>
      <p role="status" className="mt-1 text-gray-600 dark:text-gray-300">{status}</p>
    </section>
  );
}
