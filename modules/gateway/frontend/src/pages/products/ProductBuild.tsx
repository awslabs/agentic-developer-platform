import { useState } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { useFeaturesQuery } from '@/hooks/useFeatures';
import { useFlowGraph, useFlowScope } from '@/hooks/useFlowGraph';
import { useFlowActivity } from '@/hooks/useFlowActivity';
import { listFlows } from '@/services/orchestration';
import { StoryTaskBoard } from '@/components/orchestration/StoryTaskBoard';
import ProductDeliveryFlows from './ProductDeliveryFlows';
import { agentPath, workspacePath } from './productWorkspaceNavigation';
import { productServices } from './services/productServiceNavigation';

function DeliveryActivity({ productId }: { productId: string }) {
  const scope = useFlowScope();
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState('');
  const [storyPage, setStoryPage] = useState(0);
  const flows = useQuery({ queryKey: ['product-activity-flows', scope, productId, offset],
    queryFn: ({ signal }) => listFlows({ product_id: productId, limit: 25, offset, sort: 'updated' }, signal),
    enabled: !!scope, refetchInterval: 30_000, refetchOnWindowFocus: 'always' });
  const authorized = !flows.isError && flows.data?.product_id === productId ? flows.data.flows : [];
  const flowId = authorized.find(flow => flow.id === selected)?.id ?? authorized[0]?.id;
  const graph = useFlowGraph(flowId);
  const validGraph = !graph.isError && graph.data?.product_id === productId ? graph.data : undefined;
  const stories = validGraph?.nodes.filter(node => node.kind === 'story' || node.run_id) ?? [];
  const visible = stories.slice(storyPage * 20, (storyPage + 1) * 20);
  const activity = useFlowActivity(flowId, validGraph, visible, graph.dataUpdatedAt);
  if (flows.isPending) return <p role="status">Loading delivery activity…</p>;
  if (flows.isError || flows.data?.product_id !== productId) return <div role="alert">Could not load activity for this product. <button type="button" onClick={() => void flows.refetch()}>Retry</button></div>;
  return <section aria-label="Delivery agent activity">
    <p className="product-muted">Delivery activity across this product’s projects. Task boards refresh while agents work; reported task completion is separate from story acceptance.</p>
    {!authorized.length ? <p>No delivery flows found on this page.</p> : <>
      <label>Delivery flow<select value={flowId} onChange={event => { setSelected(event.target.value); setStoryPage(0); }}>{authorized.map(flow => <option key={flow.id} value={flow.id}>{flow.title}</option>)}</select></label>
      {graph.isPending && <p role="status">Loading flow activity…</p>}
      {(graph.isError || graph.data && !validGraph) && <div role="alert">Could not confirm this flow’s activity. <button type="button" onClick={() => void graph.refetch()}>Retry</button></div>}
      {validGraph && <><div className="product-section-heading"><p className="product-muted">{stories.length} stories · Refreshes every 30 seconds</p><Link className="product-action-link" to={`/flows/${encodeURIComponent(flowId!)}`}>View delivery flow</Link></div>
        {!stories.length && <p>No story runs recorded yet.</p>}
        {visible.map(node => {
          const entry = activity.item(node);
          const insight = entry?.run_insight ?? (validGraph.activity_included !== false ? node.run_insight : null);
          const history = entry?.execution_history ?? (validGraph.activity_included !== false ? node.execution_history : null);
          return <article className="product-run-entry" key={node.id} aria-label={node.title}>
            <h3>{node.title}</h3><p className="product-muted">{node.state.replace(/_/g, ' ')} · Attempt {node.attempts}</p>
            {activity.status(node) === 'loading' && validGraph.activity_included === false && <p role="status">Loading run history…</p>}
            {activity.status(node) === 'unavailable' && <p role="alert">Run history could not be confirmed. <button type="button" onClick={() => activity.retry(node)}>Retry run history</button></p>}
            {history?.runs.map(run => <p key={run.invocation_id}><Link className="product-action-link" to={`/activity?chain=${encodeURIComponent(history.run_id ?? run.invocation_id)}&highlight=${encodeURIComponent(run.invocation_id)}`}>{run.persona} · {run.status.replace(/_/g, ' ')}</Link></p>)}
            {history && !history.history_complete && <p className="product-muted">Some run history is unavailable. Open the flow to inspect recorded attempts.</p>}
            {insight && <StoryTaskBoard insight={insight} accepted={node.state === 'passed'} />}
            {!node.attempts && <p className="product-muted">No agent run has started.</p>}
          </article>;
        })}
        {stories.length > 20 && <div className="product-header-links"><button disabled={storyPage === 0} onClick={() => setStoryPage(page => page - 1)}>Previous stories</button><span>Page {storyPage + 1}</span><button disabled={(storyPage + 1) * 20 >= stories.length} onClick={() => setStoryPage(page => page + 1)}>Next stories</button></div>}
      </>}
    </>}
    {flows.data.total > 25 && <div className="product-header-links"><button disabled={offset === 0} onClick={() => { setOffset(value => value - 25); setStoryPage(0); }}>Previous flows</button><span>{offset + 1}–{Math.min(offset + 25, flows.data.total)} of {flows.data.total} flows</span><button disabled={offset + 25 >= flows.data.total} onClick={() => { setOffset(value => value + 25); setStoryPage(0); }}>Next flows</button></div>}
  </section>;
}

function ProductAgentActivity({ productId, projectId }: { productId: string; projectId: string }) {
  const features = useFeaturesQuery();
  return <section className="blueprint-card product-card product-lifecycle" aria-label="Product agent activity"><header><h2>Agent activity</h2></header>
    {features.isPending ? <p role="status">Checking activity availability…</p> : features.isError ? <p role="alert">Could not check delivery activity availability. <button onClick={() => void features.refetch()}>Retry</button></p> : features.data?.orchestration_engine ? <DeliveryActivity productId={productId} /> : <p>Delivery flows are not enabled in this environment.</p>}
    <section><h3>Service runs in this project</h3><p className="product-muted">Inspect native agent runs, schedules and retained results.</p><ul>{productServices.map(service => <li className="product-activity-row" key={service.id}><span>{service.name}</span><Link className="product-action-link" to={`${agentPath(productId, projectId, service.id)}#l5-${service.id}-runs`}>View {service.name} runs</Link></li>)}</ul></section>
    <Link className="product-action-link" to="/activity">All my agent activity, including standalone runs</Link>
  </section>;
}

export default function ProductBuild(props: { productId: string; projectId: string }) {
  const location = useLocation();
  const navigate = useNavigate();
  const activity = location.pathname.endsWith('/activity');
  const base = workspacePath(props.productId, props.projectId, 'build');
  const paths = [base, `${base}/activity`];
  return <div><nav className="product-build-tabs" aria-label="Build views" role="tablist" onKeyDown={event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? 1 : activity ? 0 : 1;
    navigate(paths[next]);
    (event.currentTarget.querySelectorAll('button')[next] as HTMLButtonElement).focus();
  }}>
    {['Delivery flows', 'Agent activity'].map((label, index) => <button type="button" key={label} id={`build-tab-${index}`} role="tab" aria-selected={activity === (index === 1)} aria-controls="product-build-panel" tabIndex={activity === (index === 1) ? 0 : -1} onClick={() => navigate(paths[index])}>{label}</button>)}
  </nav><div id="product-build-panel" role="tabpanel" aria-labelledby={`build-tab-${activity ? 1 : 0}`}>
    {activity ? <ProductAgentActivity {...props} /> : <ProductDeliveryFlows productId={props.productId} />}
  </div></div>;
}
