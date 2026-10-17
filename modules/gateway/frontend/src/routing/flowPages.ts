// Shared import functions let startup prepare the matching code without mounting
// the page or fetching its data. React.lazy still owns rendering and errors.
export const loadFlowsList = () => import('../pages/FlowsList');
export const loadFlowGraph = () => import('../pages/GraphView');
