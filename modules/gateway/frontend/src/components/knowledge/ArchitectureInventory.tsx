import type { ProductMap } from '@/services/knowledge';
import { sourceLabel } from './sourceLabel';

export function ArchitectureInventory({ map, onDirectory, onFile }: {
  map: ProductMap; onDirectory: (source: string, path: string) => void; onFile: (id: string) => void;
}) {
  return <div className="my-5 space-y-6" aria-label="Repository modules">
    {map.groups.map(group => {
      const entries = map.inventory?.filter(item => item.source_id === group.source_id) ?? [];
      return <section key={group.id}>
        <h3 className="mb-3 font-semibold">{sourceLabel(group.name)}</h3>
        {[false, true].map(support => {
          const items = entries.filter(item => item.support === support);
          if (!items.length) return null;
          return <div key={String(support)} className="mb-5">
            {support && <h4 className="mb-2 text-sm font-medium text-gray-600 dark:text-gray-400">Documentation, tests and maintenance</h4>}
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
              {items.map(item => <button key={item.path} type="button"
                aria-label={`${item.type === 'directory' ? 'Open' : 'Inspect'} ${item.path}`}
                onClick={() => item.type === 'directory' ? onDirectory(item.source_id, item.path) : onFile(item.component_id)}
                className="rounded-lg border border-gray-200 bg-white p-4 text-left hover:border-blue-500 focus-visible:outline-blue-500 dark:border-gray-700 dark:bg-gray-800">
                <span className="block break-words font-medium text-gray-900 dark:text-white">{item.name}</span>
                <span className="mt-2 block text-sm text-gray-600 dark:text-gray-400">{item.type === 'directory'
                  ? `${item.file_count.toLocaleString()} indexed source files · Explore module` : 'Source file · View evidence'}</span>
              </button>)}
            </div>
          </div>;
        })}
      </section>;
    })}
  </div>;
}
