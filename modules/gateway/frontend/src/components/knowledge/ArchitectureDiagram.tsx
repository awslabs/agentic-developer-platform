import { useId, useState } from 'react';
import type { ProductMap } from '@/services/knowledge';
import { sourceLabel } from './sourceLabel';

/** Only structured, authorized map records become SVG; no model HTML or diagram code. */
export function ArchitectureDiagram({ map, selected, onSelect }: {
  map: ProductMap; selected?: string | null; onSelect: (id: string) => void;
}) {
  const marker = `arrow-${useId().replace(/:/g, '')}`;
  const [level, setLevel] = useState<'files' | 'symbols'>('files');
  const files = map.components.filter(node => node.type === 'file');
  const useFiles = level === 'files' && files.length > 0;
  const candidates = useFiles ? files : map.components;
  const relationships = useFiles ? [...new Map(map.edges.flatMap(edge => {
    const from = map.components.find(node => node.id === edge.from_id);
    const to = map.components.find(node => node.id === edge.to_id);
    const fromFile = files.find(node => node.source_id === from?.source_id && node.file === from?.file);
    const toFile = files.find(node => node.source_id === to?.source_id && node.file === to?.file);
    return fromFile && toFile ? [[`${fromFile.id}:${toFile.id}`, { ...edge, from_id: fromFile.id, to_id: toFile.id }] as const] : [];
  })).values()] : map.edges;
  const nodes = candidates.slice(0, 40);
  const groups = map.groups.filter(group => nodes.some(node => node.group_id === group.id));
  const positions = new Map<string, { x: number; y: number }>();
  groups.forEach((group, column) => nodes.filter(node => node.group_id === group.id)
    .forEach((node, index) => positions.set(node.id, { x: column * 960 + (index % 3) * 310 + 30, y: Math.floor(index / 3) * 112 + 66 })));
  const edges = relationships.filter(edge => positions.has(edge.from_id) && positions.has(edge.to_id));
  const width = Math.max(360, groups.length * 960);
  const height = Math.max(200, ...[...positions.values()].map(position => position.y + 100));
  if (!nodes.length) return null;
  return <div className="my-4">
    <div className="mb-2 flex flex-wrap items-center gap-3 text-sm">
      <label>Detail <select aria-label="Diagram detail" value={level} onChange={event => setLevel(event.target.value as 'files' | 'symbols')}
        className="ml-2 rounded border bg-white p-1 dark:bg-gray-900"><option value="files">Files</option><option value="symbols">Files and symbols</option></select></label>
      <span>Arrows show indexed calls. Select a component for its source evidence.</span>
    </div>
    {(nodes.length < candidates.length || edges.length < relationships.length) &&
      <p className="text-sm" role="status">Diagram shows {nodes.length} of {candidates.length} components and {edges.length} of {relationships.length} call relationships. Use the repository filter and component list to explore the rest.</p>}
    <div className="max-h-[32rem] overflow-auto rounded-lg border border-gray-200 bg-gray-50 dark:border-gray-700 dark:bg-gray-900">
      <svg width={width} height={height} aria-label="Repository architecture diagram" role="group">
        <defs><marker id={marker} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 0 0 L 10 5 L 0 10 z" fill="currentColor" />
        </marker></defs>
        {groups.map((group, column) => <text key={group.id} x={column * 960 + 30} y={30} fill="currentColor" fontSize={14} fontWeight={600}>
          <title>{sourceLabel(group.name)}</title>{sourceLabel(group.name).slice(0, 34)}
        </text>)}
        {edges.map(edge => {
          const from = positions.get(edge.from_id)!; const to = positions.get(edge.to_id)!;
          const forward = to.x > from.x;
          const x1 = from.x + 250; const y1 = from.y + 28; const x2 = forward ? to.x : to.x + 250; const y2 = to.y + 28;
          const bend = Math.max(x1, x2) + 35;
          return <path key={edge.id} d={edge.from_id === edge.to_id
            ? `M ${x1} ${y1 - 8} C ${bend + 15} ${y1 - 55}, ${bend + 15} ${y1 + 55}, ${x2} ${y2 + 8}`
            : forward ? `M ${x1} ${y1} C ${x1 + 30} ${y1}, ${x2 - 30} ${y2}, ${x2} ${y2}` : `M ${x1} ${y1} C ${bend} ${y1}, ${bend} ${y2}, ${x2} ${y2}`}
            fill="none" stroke="currentColor" opacity={selected ? (edge.from_id === selected || edge.to_id === selected ? 0.9 : 0.12) : 0.45} strokeWidth={1.5} markerEnd={`url(#${marker})`}>
            <title>{map.components.find(node => node.id === edge.from_id)?.name} calls {map.components.find(node => node.id === edge.to_id)?.name}</title>
          </path>;
        })}
        {nodes.map(node => {
          const position = positions.get(node.id)!;
          const label = node.type === 'file' ? node.file.split('/').pop() || node.name : node.name;
          const detail = node.type === 'file' ? node.file.split('/').slice(0, -1).slice(-2).join('/') : node.file.split('/').pop() || '';
          return <g key={node.id} transform={`translate(${position.x}, ${position.y})`} role="button" tabIndex={0}
            aria-label={`Inspect ${node.name}`} aria-pressed={selected === node.id} className="cursor-pointer outline-offset-2"
            onClick={() => onSelect(node.id)} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); onSelect(node.id); } }}>
            <title>{node.name} — {node.file}</title>
            <rect width={250} height={56} rx={8} className={selected === node.id ? 'fill-blue-100 dark:fill-blue-950' : 'fill-white dark:fill-gray-800'} stroke="currentColor" strokeWidth={selected === node.id ? 2 : 1} />
            <text x={12} y={23} fill="currentColor" fontSize={13}>{label.slice(0, 31)}{label.length > 31 ? '…' : ''}</text>
            <text x={12} y={43} fill="currentColor" opacity={0.7} fontSize={11}>{node.type} · {detail.slice(0, 29)}</text>
          </g>;
        })}
      </svg>
    </div>
    {useFiles && <p className="mt-2 text-sm">Calls are grouped by source file. A loop represents calls within one file.</p>}
    {!edges.length && <p className="mt-2 text-sm">No calls are available in this view. This does not prove the components are independent.</p>}
  </div>;
}
