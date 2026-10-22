/**
 * Add Asset Dialog — modal for adding repos, URLs, or docs.
 *
 * Repo picker, public URLs, and documents in authorized S3 locations.
 * Repo picker powered by GET /api/agent-context/github/accessible-repos (PR #1907).
 */

import { useState, useCallback, useEffect, useRef } from 'react';
import { Modal, ModalFooter } from '@/components/ui/Modal';
import { Button } from '@/components/ui/Button';
import { Input } from '@/components/ui/Input';
import { Tabs, TabsList, Tab, TabPanel } from '@/components/ui/Tabs';
import { getAccessibleRepos, createAsset } from '@/services/knowledge';
import type { AccessibleRepo } from '@/types';

export interface AddAssetDialogProps {
  isOpen: boolean;
  onClose: () => void;
  onAssetAdded: () => void;
  scope: 'personal' | 'tenant';
}

export function AddAssetDialog({ isOpen, onClose, onAssetAdded, scope }: AddAssetDialogProps) {
  const [activeTab, setActiveTab] = useState('repo');
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Repo picker state
  const [repos, setRepos] = useState<AccessibleRepo[]>([]);
  const [repoSearch, setRepoSearch] = useState('');
  const [reposLoading, setReposLoading] = useState(false);
  const [selectedRepo, setSelectedRepo] = useState<AccessibleRepo | null>(null);

  // Public repo URL state — public/OSS repos can't be enumerated by the
  // installed-App picker, so they're added by pasting the GitHub URL directly.
  // The backend accepts any public github.com repo as shared scope (no App
  // installation needed). See knowledge/accessibility.py check_repo_public.
  const [repoUrlInput, setRepoUrlInput] = useState('');

  // URL input state
  const [urlInput, setUrlInput] = useState('');
  const [urlDisplayName, setUrlDisplayName] = useState('');

  // Existing S3 document input state
  const [docSource, setDocSource] = useState('');
  const [docName, setDocName] = useState('');

  const searchTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Fetch repos when dialog opens or search changes
  const fetchRepos = useCallback(async (search?: string) => {
    setReposLoading(true);
    try {
      const response = await getAccessibleRepos({ search, page: 1, pageSize: 20 });
      setRepos(response.repos);
    } catch {
      setRepos([]);
    } finally {
      setReposLoading(false);
    }
  }, []);

  useEffect(() => {
    if (isOpen && activeTab === 'repo') {
      fetchRepos(repoSearch || undefined);
    }
  }, [isOpen, activeTab, fetchRepos, repoSearch]);

  // Debounced search for repos
  const handleRepoSearchChange = useCallback(
    (value: string) => {
      setRepoSearch(value);
      if (searchTimeoutRef.current) {
        clearTimeout(searchTimeoutRef.current);
      }
      searchTimeoutRef.current = setTimeout(() => {
        fetchRepos(value || undefined);
      }, 300);
    },
    [fetchRepos],
  );

  // Reset state on close
  useEffect(() => {
    if (!isOpen) {
      setActiveTab('repo');
      setError(null);
      setSelectedRepo(null);
      setRepoSearch('');
      setRepoUrlInput('');
      setUrlInput('');
      setUrlDisplayName('');
      setDocName('');
      setDocSource('');
      setIsSubmitting(false);
    }
  }, [isOpen]);

  const handleSubmit = async () => {
    setError(null);
    setIsSubmitting(true);

    try {
      if (activeTab === 'repo') {
        // A pasted public-repo URL takes precedence over a picker selection.
        const typedUrl = repoUrlInput.trim();
        if (typedUrl) {
          if (!/^(https:\/\/github\.com\/|git@github\.com:)/.test(typedUrl)) {
            setError('Enter a GitHub repo URL, e.g. https://github.com/owner/repo');
            setIsSubmitting(false);
            return;
          }
          const fullName = typedUrl
            .replace(/^https:\/\/github\.com\//, '')
            .replace(/^git@github\.com:/, '')
            .replace(/\.git$/, '')
            .replace(/\/$/, '');
          await createAsset({
            asset_type: 'repo',
            source_ref: typedUrl,
            display_name: fullName || typedUrl,
            scope,
          });
        } else if (selectedRepo) {
          await createAsset({
            asset_type: 'repo',
            source_ref: selectedRepo.url,
            display_name: selectedRepo.fullName,
            scope,
          });
        } else {
          setError('Select a repository or paste a public GitHub repo URL');
          setIsSubmitting(false);
          return;
        }
      } else if (activeTab === 'url') {
        if (!urlInput.trim()) {
          setError('Please enter a URL');
          setIsSubmitting(false);
          return;
        }
        await createAsset({
          asset_type: 'url',
          source_ref: urlInput.trim(),
          display_name: urlDisplayName.trim() || undefined,
          scope,
        });
      } else if (activeTab === 'doc') {
        if (!/^s3:\/\/[^/\s]+\/[^\s]+$/.test(docSource.trim())) {
          setError('Enter an S3 document URI, e.g. s3://bucket/path/document.pdf');
          setIsSubmitting(false);
          return;
        }
        await createAsset({
          asset_type: 'doc',
          source_ref: docSource.trim(),
          display_name: docName.trim() || undefined,
          scope,
        });
      }

      onAssetAdded();
      onClose();
    } catch (err: unknown) {
      if (err && typeof err === 'object' && 'message' in err) {
        setError(String((err as { message: string }).message));
      } else if (err && typeof err === 'object' && 'detail' in err) {
        const detail = (err as { detail: unknown }).detail;
        if (typeof detail === 'string') {
          setError(detail);
        } else if (detail && typeof detail === 'object' && 'message' in detail) {
          setError(String((detail as { message: string }).message));
        } else {
          setError('Failed to add asset');
        }
      } else {
        setError('Failed to add asset');
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <Modal isOpen={isOpen} onClose={onClose} title="Add Asset" size="lg">
      <Tabs defaultValue="repo" onChange={setActiveTab}>
        <TabsList>
          <Tab value="repo">Repository</Tab>
          <Tab value="url">URL</Tab>
          <Tab value="doc">Document</Tab>
        </TabsList>

        {/* Repo picker */}
        <TabPanel value="repo">
          <div className="space-y-3">
            {/* Public / OSS repo by URL — can't be enumerated by the picker */}
            <div className="space-y-1">
              <label className="block text-sm font-medium text-gray-700 dark:text-gray-300">
                Public repo URL
              </label>
              <Input
                placeholder="https://github.com/owner/repo"
                value={repoUrlInput}
                onChange={(e) => setRepoUrlInput(e.target.value)}
              />
              <p className="text-xs text-gray-500 dark:text-gray-400">
                Paste any public GitHub repo. For private repos, select one below
                (requires the GitHub App installed).
              </p>
            </div>

            <div className="flex items-center gap-2 text-xs text-gray-400 dark:text-gray-500">
              <span className="flex-1 border-t border-gray-200 dark:border-gray-700" />
              or pick an installed repo
              <span className="flex-1 border-t border-gray-200 dark:border-gray-700" />
            </div>

            <Input
              placeholder="Search repositories..."
              value={repoSearch}
              onChange={(e) => handleRepoSearchChange(e.target.value)}
              disabled={repoUrlInput.trim().length > 0}
            />
            <div className="max-h-60 overflow-y-auto border border-gray-200 dark:border-gray-700 rounded-md">
              {reposLoading && (
                <div className="p-4 text-center text-sm text-gray-500 dark:text-gray-400">
                  Loading repositories...
                </div>
              )}
              {!reposLoading && repos.length === 0 && (
                <div className="p-4 text-center text-sm text-gray-500 dark:text-gray-400">
                  No repositories found. Ensure a GitHub App is installed.
                </div>
              )}
              {!reposLoading &&
                repos.map((repo) => (
                  <button
                    key={repo.fullName}
                    type="button"
                    className={`w-full text-left px-4 py-2 text-sm border-b last:border-b-0 border-gray-100 dark:border-gray-700 hover:bg-gray-50 dark:hover:bg-gray-800 transition-colors ${
                      selectedRepo?.fullName === repo.fullName
                        ? 'bg-primary-50 dark:bg-primary-900/20 border-l-2 border-l-primary-500'
                        : ''
                    }`}
                    onClick={() => setSelectedRepo(repo)}
                  >
                    <div className="flex items-center justify-between">
                      <span className="font-medium text-gray-900 dark:text-white">
                        {repo.fullName}
                      </span>
                      {repo.private && (
                        <span className="text-xs text-gray-500 dark:text-gray-400 bg-gray-100 dark:bg-gray-700 px-1.5 py-0.5 rounded">
                          Private
                        </span>
                      )}
                    </div>
                  </button>
                ))}
            </div>
            {selectedRepo && (
              <p className="text-sm text-gray-600 dark:text-gray-400">
                Selected: <span className="font-medium">{selectedRepo.fullName}</span>
              </p>
            )}
          </div>
        </TabPanel>

        {/* URL input */}
        <TabPanel value="url">
          <div className="space-y-3">
            <Input
              placeholder="https://example.com/docs/page"
              value={urlInput}
              onChange={(e) => setUrlInput(e.target.value)}
              label="URL"
            />
            <Input
              placeholder="Optional display name"
              value={urlDisplayName}
              onChange={(e) => setUrlDisplayName(e.target.value)}
              label="Display Name"
            />
          </div>
        </TabPanel>

        {/* Register an existing document; source authorization is enforced by the API. */}
        <TabPanel value="doc">
          <div className="space-y-3">
            <Input
              id="knowledge-document-source"
              placeholder="s3://bucket/path/document.pdf"
              value={docSource}
              onChange={(e) => setDocSource(e.target.value)}
              label="S3 document URI"
            />
            <Input
              placeholder="Optional display name"
              value={docName}
              id="knowledge-document-name"
              onChange={(e) => setDocName(e.target.value)}
              label="Display Name"
            />
            <p className="text-xs text-gray-500 dark:text-gray-400">
              Use a document already stored in your authorized S3 location. To add a web page,
              use the URL tab. File upload from your device is not yet available.
            </p>
          </div>
        </TabPanel>
      </Tabs>

      {error && (
        <div className="mt-3 rounded-md bg-red-50 dark:bg-red-900/20 p-3">
          <p className="text-sm text-red-700 dark:text-red-300">{error}</p>
        </div>
      )}

      <ModalFooter>
        <Button variant="secondary" onClick={onClose} disabled={isSubmitting}>
          Cancel
        </Button>
        <Button onClick={handleSubmit} disabled={isSubmitting}>
          {isSubmitting ? 'Adding...' : 'Add Asset'}
        </Button>
      </ModalFooter>
    </Modal>
  );
}
