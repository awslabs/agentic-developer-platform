/**
 * Knowledge Management Page — responsive asset list and detail cards.
 */

import { useState, useEffect, useCallback, useRef, useMemo } from 'react';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { Tabs, TabsList, Tab, TabPanel } from '@/components/ui/Tabs';
import { AddAssetDialog } from '@/components/knowledge/AddAssetDialog';
import { BulkUploadDialog } from '@/components/knowledge/BulkUploadDialog';
import { AssetStatusChips } from '@/components/knowledge/AssetStatusChips';
import { listAssets, getAssetDetail, deleteAsset, reindexAsset } from '@/services/knowledge';
import { useToast } from '@/contexts/ToastContext';
import type { KnowledgeAsset, AssetQuotaInfo } from '@/types';

// ---------------------------------------------------------------------------
// Status chip variant mapping
// ---------------------------------------------------------------------------

function statusVariant(status: string): 'success' | 'warning' | 'danger' | 'info' | 'default' {
  switch (status) {
    case 'indexed':
      return 'success';
    case 'queued':
    case 'indexing':
      return 'info';
    case 'failed':
      return 'danger';
    case 'registered':
      return 'warning';
    default:
      return 'default';
  }
}

function assetTypeIcon(type: string): string {
  switch (type) {
    case 'repo':
      return '📦';
    case 'url':
      return '🔗';
    case 'doc':
      return '📄';
    default:
      return '📁';
  }
}

function formatDate(dateStr: string | null): string {
  if (!dateStr) return '-';
  return new Date(dateStr).toLocaleDateString();
}

// ---------------------------------------------------------------------------
// Main page component
// ---------------------------------------------------------------------------

export default function Knowledge() {
  const toast = useToast();
  const toastRef = useRef(toast);
  toastRef.current = toast;

  // Asset list state
  const [assets, setAssets] = useState<KnowledgeAsset[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [hasMore, setHasMore] = useState(false);
  const [quota, setQuota] = useState<AssetQuotaInfo | null>(null);

  // Scope filter (tab)
  const [scopeFilter, setScopeFilter] = useState<string | undefined>(undefined);

  // Selected asset for detail
  const [selectedAssetId, setSelectedAssetId] = useState<string | null>(null);
  const [selectedAsset, setSelectedAsset] = useState<KnowledgeAsset | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailAttempt, setDetailAttempt] = useState(0);
  const detailHeadingRef = useRef<HTMLHeadingElement>(null);
  const selectedButtonRef = useRef<HTMLButtonElement | null>(null);

  // Add dialog
  const [showAddDialog, setShowAddDialog] = useState(false);
  const [showBulkUpload, setShowBulkUpload] = useState(false);

  // Load assets
  const loadAssets = useCallback(async () => {
    setIsLoading(true);
    try {
      const response = await listAssets({
        scope: scopeFilter,
        page,
        pageSize: 20,
      });
      setAssets(response.items);
      setTotal(response.total);
      setHasMore(response.hasMore);
      setQuota(response.quota);
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : 'Failed to load assets';
      toastRef.current.error(message);
    } finally {
      setIsLoading(false);
    }
  }, [scopeFilter, page]);

  useEffect(() => {
    loadAssets();
  }, [loadAssets]);

  // Load asset detail
  useEffect(() => {
    let cancelled = false;
    setSelectedAsset(null);
    if (!selectedAssetId) {
      setDetailLoading(false);
      selectedButtonRef.current?.focus();
      return;
    }
    setDetailLoading(true);
    getAssetDetail(selectedAssetId)
      .then((asset) => {
        if (!cancelled) setSelectedAsset(asset);
      })
      .catch(() => {
        if (cancelled) return;
        setSelectedAsset(null);
        toastRef.current.error('Failed to load asset detail');
      })
      .finally(() => {
        if (!cancelled) setDetailLoading(false);
      });

    return () => { cancelled = true; };
  }, [selectedAssetId, detailAttempt]);

  useEffect(() => {
    if (selectedAsset?.id === selectedAssetId) detailHeadingRef.current?.focus();
  }, [selectedAsset?.id, selectedAssetId]);

  // Handlers
  const handleScopeChange = (value: string) => {
    setScopeFilter(value === 'all' ? undefined : value);
    setPage(1);
    setSelectedAssetId(null);
  };

  const handleAssetAdded = () => {
    loadAssets();
    toastRef.current.success('Asset added successfully');
  };

  const handleDelete = async (assetId: string) => {
    try {
      await deleteAsset(assetId);
      toastRef.current.success('Asset removed');
      if (selectedAssetId === assetId) {
        setSelectedAssetId(null);
      }
      loadAssets();
    } catch {
      toastRef.current.error('Failed to remove asset');
    }
  };

  const handleReindex = async (assetId: string) => {
    try {
      const updated = await reindexAsset(assetId);
      toastRef.current.success('Asset re-queued for indexing');
      if (selectedAssetId === assetId) {
        setSelectedAsset(updated);
      }
      loadAssets();
    } catch {
      toastRef.current.error('Failed to reindex asset');
    }
  };

  // Refresh asset list when ingestion status transitions (live polling callback)
  const handleStatusChange = useCallback(
    (_oldStatus: string | null, newStatus: string | null) => {
      // Refresh the list to update the badge when a terminal state is reached
      // or when the status transitions (queued→indexing, indexing→indexed, etc.)
      if (newStatus) {
        loadAssets();
      }
    },
    [loadAssets],
  );

  // Determine if the selected asset is in a non-terminal state (should poll)
  const shouldPollDetail = useMemo(() => {
    if (!selectedAsset) return false;
    const terminalStatuses = new Set(['indexed', 'failed', 'removed']);
    return !terminalStatuses.has(selectedAsset.status);
  }, [selectedAsset]);

  return (
    <div className="space-y-6">
      {/* Page header */}
      <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0">
          <h1 className="text-2xl font-bold text-gray-900 dark:text-white">Knowledge</h1>
          <p className="text-gray-600 dark:text-gray-400">
            Manage knowledge assets — repos, URLs, and documents.
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap gap-2">
          <Button variant="secondary" onClick={() => setShowBulkUpload(true)}>
            Bulk Upload
          </Button>
          <Button onClick={() => setShowAddDialog(true)}>Add Asset</Button>
        </div>
      </div>

      <div className="grid grid-cols-1 items-start gap-6 xl:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
        <section aria-label="Assets" className={`min-w-0 ${selectedAssetId ? 'hidden xl:block' : ''}`}>
          <Card padding="none" className="overflow-hidden">
            <div className="px-6 pt-6 pb-4">
              <h2 className="text-lg font-semibold text-gray-900 dark:text-white">Assets</h2>
            </div>
            {/* Scope tabs */}
            <Tabs defaultValue="all" onChange={handleScopeChange}>
              <TabsList className="px-2 overflow-x-auto">
                <Tab value="all">All</Tab>
                <Tab value="personal">Personal</Tab>
                <Tab value="tenant">Tenant</Tab>
              </TabsList>

              <TabPanel value="all" className="!py-0"><span /></TabPanel>
              <TabPanel value="personal" className="!py-0"><span /></TabPanel>
              <TabPanel value="tenant" className="!py-0"><span /></TabPanel>
            </Tabs>

            {/* Quota bar */}
            {quota && (
              <div className="px-6 py-3 text-xs text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700 flex flex-wrap gap-x-3 gap-y-1">
                {quota.repos && (
                  <span>
                    Repos: {quota.repos.used}/{quota.repos.limit}
                  </span>
                )}
                {quota.urls && (
                  <span>
                    URLs: {quota.urls.used}/{quota.urls.limit}
                  </span>
                )}
                {quota.docs && (
                  <span>
                    Docs: {quota.docs.used}/{quota.docs.limit}
                  </span>
                )}
              </div>
            )}

            {/* Asset list */}
            <div className="max-h-[36rem] overflow-y-auto">
              {isLoading && (
                <div className="flex justify-center py-8">
                  <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-primary-600" />
                </div>
              )}

              {!isLoading && assets.length === 0 && (
                <div className="text-center py-8 px-4">
                  <p className="text-sm text-gray-500 dark:text-gray-400">
                    No assets yet. Click "Add Asset" to get started.
                  </p>
                </div>
              )}

              {!isLoading &&
                assets.map((asset) => (
                  <button
                    key={asset.id}
                    type="button"
                    ref={(button) => {
                      if (button && asset.id === selectedAssetId) selectedButtonRef.current = button;
                    }}
                    aria-pressed={selectedAssetId === asset.id}
                    aria-controls="knowledge-asset-detail"
                    className={`w-full text-left px-6 py-4 border-b border-gray-100 dark:border-gray-700 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-primary-500 ${
                      selectedAssetId === asset.id
                        ? 'bg-primary-50 dark:bg-primary-900/20'
                        : 'hover:bg-gray-50 dark:hover:bg-gray-700'
                    }`}
                    onClick={(event) => {
                      selectedButtonRef.current = event.currentTarget;
                      setSelectedAssetId(asset.id);
                    }}
                  >
                    <div className="flex items-center gap-2">
                      <span className="text-base" aria-hidden="true">
                        {assetTypeIcon(asset.assetType)}
                      </span>
                      <span className="min-w-0 flex-1 truncate text-sm font-medium text-gray-900 dark:text-white">
                        {asset.displayName || asset.sourceRef}
                      </span>
                      <Badge variant={statusVariant(asset.status)} size="sm">
                        {asset.status}
                      </Badge>
                    </div>
                    <div className="ml-7 mt-0.5 text-xs text-gray-500 dark:text-gray-400 truncate">
                      {asset.sourceRef}
                    </div>
                  </button>
                ))}

              {/* Pagination */}
              {hasMore && !isLoading && (
                <div className="p-3 text-center">
                  <Button variant="secondary" size="sm" onClick={() => setPage(page + 1)}>
                    Load More
                  </Button>
                </div>
              )}
            </div>

            {/* List footer */}
            {!isLoading && total > 0 && (
              <div className="px-6 py-3 text-sm text-gray-500 dark:text-gray-400 border-t border-gray-200 dark:border-gray-700">
                {total} asset{total !== 1 ? 's' : ''}
              </div>
            )}
          </Card>
        </section>

        <section id="knowledge-asset-detail" aria-label="Asset details" className={`min-w-0 ${selectedAssetId ? '' : 'hidden xl:block'}`}>
          <Card>
            {selectedAssetId && (
              <Button variant="ghost" size="sm" className="mb-4 xl:hidden" onClick={() => setSelectedAssetId(null)}>
                Back to assets
              </Button>
            )}
            {!selectedAssetId && (
              <div className="flex min-h-48 items-center justify-center text-gray-500 dark:text-gray-400">
                <p className="text-sm">Select an asset to view details</p>
              </div>
            )}

            {selectedAssetId && detailLoading && (
              <div className="flex justify-center py-8">
                <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-primary-600" />
              </div>
            )}

            {selectedAssetId && !detailLoading && !selectedAsset && (
              <div className="space-y-4 py-8">
                <p role="alert" className="text-sm text-red-700 dark:text-red-300">
                  Unable to load this asset.
                </p>
                <Button variant="secondary" onClick={() => setDetailAttempt((attempt) => attempt + 1)}>
                  Try again
                </Button>
              </div>
            )}

            {selectedAsset && !detailLoading && (
              <div className="space-y-6">
                {/* Header */}
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    <h2 ref={detailHeadingRef} tabIndex={-1} className="text-lg font-semibold text-gray-900 dark:text-white [overflow-wrap:anywhere] focus:outline-none">
                      {selectedAsset.displayName || selectedAsset.sourceRef}
                    </h2>
                    <p className="text-sm text-gray-500 dark:text-gray-400 mt-1 [overflow-wrap:anywhere]">
                      {selectedAsset.sourceRef}
                    </p>
                  </div>
                  <Badge variant={statusVariant(selectedAsset.status)}>
                    {selectedAsset.status}
                  </Badge>
                </div>

                {/* Metadata grid */}
                <div className="grid grid-cols-2 gap-4 text-sm [overflow-wrap:anywhere]">
                  <div>
                    <span className="text-gray-500 dark:text-gray-400">Type</span>
                    <p className="font-medium text-gray-900 dark:text-white capitalize">
                      {selectedAsset.assetType}
                    </p>
                  </div>
                  <div>
                    <span className="text-gray-500 dark:text-gray-400">Scope</span>
                    <p className="font-medium text-gray-900 dark:text-white">
                      {selectedAsset.ownerSub ? 'Personal' : 'Tenant'}
                    </p>
                  </div>
                  <div>
                    <span className="text-gray-500 dark:text-gray-400">Created</span>
                    <p className="font-medium text-gray-900 dark:text-white">
                      {formatDate(selectedAsset.createdAt)}
                    </p>
                  </div>
                  <div>
                    <span className="text-gray-500 dark:text-gray-400">Updated</span>
                    <p className="font-medium text-gray-900 dark:text-white">
                      {formatDate(selectedAsset.updatedAt)}
                    </p>
                  </div>
                  <div>
                    <span className="text-gray-500 dark:text-gray-400">Retries</span>
                    <p className="font-medium text-gray-900 dark:text-white">
                      {selectedAsset.retryCount}
                    </p>
                  </div>
                  <div>
                    <span className="text-gray-500 dark:text-gray-400">Registered By</span>
                    <p className="font-medium text-gray-900 dark:text-white">
                      {selectedAsset.registeredBy || '-'}
                    </p>
                  </div>
                </div>

                {/* Index status chips (Story G — per-tool status; Story 3 #2309 — all types; Story 5 #2310 — live) */}
                <div>
                  <p className="text-xs font-medium text-gray-500 dark:text-gray-400 mb-1.5">
                    Indexing Status
                  </p>
                  <AssetStatusChips
                    assetId={selectedAsset.id}
                    assetType={selectedAsset.assetType}
                    enablePolling={shouldPollDetail}
                    onStatusChange={handleStatusChange}
                  />
                </div>

                {/* Error display */}
                {selectedAsset.lastError && (
                  <div className="rounded-md bg-red-50 dark:bg-red-900/20 p-3 [overflow-wrap:anywhere]">
                    <p className="text-xs font-medium text-red-800 dark:text-red-200 mb-1">
                      Last Error
                    </p>
                    <p className="text-sm text-red-700 dark:text-red-300">
                      {selectedAsset.lastError}
                    </p>
                  </div>
                )}

                {/* Actions */}
                <div className="flex flex-wrap gap-2 pt-4 border-t border-gray-200 dark:border-gray-700">
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => handleReindex(selectedAsset.id)}
                  >
                    Reindex
                  </Button>
                  <Button
                    variant="danger"
                    size="sm"
                    onClick={() => handleDelete(selectedAsset.id)}
                  >
                    Remove
                  </Button>
                </div>
              </div>
            )}
          </Card>
        </section>
      </div>

      {/* Add asset dialog */}
      <AddAssetDialog
        isOpen={showAddDialog}
        onClose={() => setShowAddDialog(false)}
        onAssetAdded={handleAssetAdded}
        scope={scopeFilter === 'tenant' ? 'tenant' : 'personal'}
      />

      {/* Bulk upload dialog */}
      <BulkUploadDialog
        isOpen={showBulkUpload}
        onClose={() => setShowBulkUpload(false)}
        onAssetsAdded={handleAssetAdded}
        scope={scopeFilter === 'tenant' ? 'tenant' : 'personal'}
      />
    </div>
  );
}
