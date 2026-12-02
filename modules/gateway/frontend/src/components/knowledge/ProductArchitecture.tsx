import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { Button } from '@/components/ui/Button';
import { getProductContextConfiguration, type ProductContextConfigurationView } from '@/services/knowledge';
import { workspacePath } from '@/pages/products/productWorkspaceNavigation';
import { ProductContextSetup } from './ProductContextSetup';
import { SavedArchitectureViews } from './SavedArchitectureViews';
import type { ArchitectureView } from '@/services/knowledge';
import { ProductExplore } from './ProductExplore';
import { ProductGuidesPanel } from './ProductGuidesPanel';
import { ProductKnowledgeAnswer } from './ProductKnowledgeAnswer';

export function ProductArchitecture({ productId, projectId, embeddedView }: { productId: string; projectId: string; embeddedView?: 'map' | 'guides' }) {
  const [selectedTab, setView] = useState<'map' | 'guides'>('map');
  const view = embeddedView ?? selectedTab;
  const [configuration, setConfiguration] = useState<ProductContextConfigurationView | null>(null);
  const [settingsError, setSettingsError] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [revision, setRevision] = useState(0);
  const [savedRevision, setSavedRevision] = useState(0);
  const [selectedView, setSelectedView] = useState<ArchitectureView | null>(null);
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
  const canSetUp = current?.can_configure && (current.availability.structure || current.availability.documentation);
  const refresh = () => setRevision(value => value + 1);
  const sourcesLink = <Link className="text-blue-600 underline dark:text-blue-400" to={`${workspacePath(productId, projectId, 'knowledge')}?view=sources`}>View sources and indexing status</Link>;
  return <div>
    <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
      {!embeddedView && <nav aria-label="Architecture views" className="flex gap-2">
        <Button variant={view === 'map' ? 'primary' : 'secondary'} aria-pressed={view === 'map'} onClick={() => setView('map')}>Map</Button>
        <Button variant={view === 'guides' ? 'primary' : 'secondary'} aria-pressed={view === 'guides'} onClick={() => setView('guides')}>Guides</Button>
      </nav>}
      <Link className="text-blue-600 underline dark:text-blue-400" to={`/chat?${new URLSearchParams({ product: productId, project: projectId })}`}>Open Product chat</Link>
    </div>
    <ProductKnowledgeAnswer key={`answer:${productId}`} productId={productId} />
    {view === 'map' && <SavedArchitectureViews key={productId} productId={productId} revision={savedRevision} onSelect={setSelectedView} />}
    {view === 'map' ? <ProductExplore key={`${productId}:${selectedView?.id ?? ''}`} sourceIds={selectedView?.product_id === productId ? selectedView.source_ids : undefined} onSaved={() => setSavedRevision(value => value + 1)} productId={productId} refreshKey={revision} onRefresh={refresh} emptyState={<div className="mt-3 space-y-3">
      <p>{settingsError ? 'Indexing settings could not be checked. Refresh to try again.'
        : !current ? 'Checking architecture indexing availability…'
          : !current.availability.structure ? 'Architecture indexing is unavailable in this deployment. A platform operator must make structural indexing available before a map can be built.'
            : !current.effective.capabilities.structure ? 'Architecture indexing is off for this Product. Enable Architecture maps in indexing settings and select repositories, then index those sources from Knowledge.'
              : 'No current structural index is available. Check repository connections and indexing status in Knowledge.'}</p>
      {current && !current.can_configure && current.availability.structure && !current.effective.capabilities.structure &&
        <p>A Product owner or platform administrator can enable architecture indexing.</p>}
      {sourcesLink}
    </div>} /> : <ProductGuidesPanel key={productId} productId={productId} emptyState={<div className="mt-3 space-y-3">
      <p>{settingsError ? 'Indexing settings could not be checked. Refresh to try again.'
        : !current ? 'Checking guide availability…'
          : !current.availability.documentation ? 'Guide indexing is unavailable in this deployment.'
            : !current.effective.capabilities.documentation ? 'Guides are off for this Product. Enable guides in indexing settings and index the selected sources.'
              : 'Check repository connections and indexing status in Knowledge.'}</p>
      {sourcesLink}
    </div>} />}
    {canSetUp && <Button type="button" variant="secondary" aria-expanded={showSettings} onClick={() => setShowSettings(value => !value)}>
      {showSettings ? 'Close indexing settings' : 'Architecture indexing settings'}
    </Button>}
    {canSetUp && showSettings && <div className="mt-4"><ProductContextSetup productId={productId} onChanged={refresh} /></div>}
  </div>;
}
