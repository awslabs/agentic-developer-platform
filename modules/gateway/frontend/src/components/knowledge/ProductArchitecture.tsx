import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { Button } from '@/components/ui/Button';
import { getProductContextConfiguration, type ProductContextConfigurationView } from '@/services/knowledge';
import { workspacePath } from '@/pages/products/productWorkspaceNavigation';
import { ProductContextSetup } from './ProductContextSetup';
import { ProductExplore } from './ProductExplore';

export function ProductArchitecture({ productId, projectId }: { productId: string; projectId: string }) {
  const [configuration, setConfiguration] = useState<ProductContextConfigurationView | null>(null);
  const [settingsError, setSettingsError] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setConfiguration(null);
    setSettingsError(false);
    setShowSettings(false);
    void getProductContextConfiguration(productId, controller.signal)
      .then(value => { if (!controller.signal.aborted) setConfiguration(value); })
      .catch(() => { if (!controller.signal.aborted) setSettingsError(true); });
    return () => controller.abort();
  }, [productId, revision]);
  const current = configuration?.product_id === productId ? configuration : null;
  const canSetUp = current?.can_configure && current.availability.structure;
  const refresh = () => setRevision(value => value + 1);
  return <div>
    <ProductExplore productId={productId} refreshKey={revision} onRefresh={refresh} emptyState={<div className="mt-3 space-y-3">
      <p>{settingsError ? 'Indexing settings could not be checked. Refresh to try again.'
        : !current ? 'Checking architecture indexing availability…'
          : !current.availability.structure ? 'Architecture indexing is unavailable in this deployment. A platform operator must make structural indexing available before a map can be built.'
            : !current.effective.capabilities.structure ? 'Architecture indexing is off for this Product. Enable Structure in indexing settings and select repositories, then index those sources from Knowledge.'
              : 'No current structural index is available. Check repository connections and indexing status in Knowledge.'}</p>
      {current && !current.can_configure && current.availability.structure && !current.effective.capabilities.structure &&
        <p>A Product owner or platform administrator can enable architecture indexing.</p>}
      <Link className="text-blue-600 underline dark:text-blue-400" to={workspacePath(productId, projectId, 'knowledge')}>View sources and indexing status</Link>
    </div>} />
    {canSetUp && <Button type="button" variant="secondary" aria-expanded={showSettings} onClick={() => setShowSettings(value => !value)}>
      {showSettings ? 'Close indexing settings' : 'Architecture indexing settings'}
    </Button>}
    {canSetUp && showSettings && <div className="mt-4"><ProductContextSetup productId={productId} onChanged={refresh} /></div>}
  </div>;
}
