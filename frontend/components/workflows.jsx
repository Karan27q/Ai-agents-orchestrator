import React, { useState, useEffect, useRef } from 'react';
import { parseUtcDate } from '../config.js';
import { 
  GitBranch, Plus, Save, Play, X, Trash2, ArrowRight, Settings, 
  Terminal, Shield, FileCode, CheckCircle, RefreshCw, Layers, Clock
} from 'lucide-react';

export function WorkflowsView({ apiFetch, user, initialRunId, onClearInitialRun }) {
  const [workflows, setWorkflows] = useState([]);
  const [activeWorkflow, setActiveWorkflow] = useState(null);
  const [activeRun, setActiveRun] = useState(null);
  const [logs, setLogs] = useState([]);
  const [isBuilding, setIsBuilding] = useState(false);
  const [showLogsModal, setShowLogsModal] = useState(false);
  const [historyWorkflow, setHistoryWorkflow] = useState(null);
  const [workflowRuns, setWorkflowRuns] = useState([]);
  
  // Builder state
  const [nodes, setNodes] = useState([]);
  const [edges, setEdges] = useState([]);
  const [selectedNode, setSelectedNode] = useState(null);
  const [connectionSource, setConnectionSource] = useState(null);
  const [wfName, setWfName] = useState('New Workflow');
  const [wfDesc, setWfDesc] = useState('');

  const dragNodeRef = useRef(null);
  const dragOffsetRef = useRef({ x: 0, y: 0 });
  const canvasRef = useRef(null);

  const canEdit = ['Super Admin', 'Org Admin', 'Workflow Developer', 'Research Manager'].includes(user?.role);
  const canDelete = ['Super Admin', 'Org Admin'].includes(user?.role);

  const loadWorkflows = async () => {
    try {
      const data = await apiFetch('/workflows');
      setWorkflows(data);
    } catch (err) {
      console.error(err);
    }
  };

  useEffect(() => {
    loadWorkflows();
  }, []);

  useEffect(() => {
    if (!initialRunId) return;
    apiFetch(`/workflows/runs/${initialRunId}`)
      .then((runData) => {
        setActiveRun(runData);
        setLogs(runData.logs ? runData.logs.split('\n') : []);
        setShowLogsModal(true);
      })
      .catch((err) => console.error(err))
      .finally(() => {
        if (onClearInitialRun) onClearInitialRun();
      });
  }, [initialRunId]);

  // Poll active run logs only while the modal is open and the run is still active
  useEffect(() => {
    if (!showLogsModal || !activeRun || activeRun.status === 'completed' || activeRun.status === 'failed') return;

    const runId = activeRun.id;
    const interval = setInterval(async () => {
      try {
        const runData = await apiFetch(`/workflows/runs/${runId}`);
        setActiveRun(runData);
        setLogs(runData.logs ? runData.logs.split('\n') : []);

        if (runData.status === 'completed' || runData.status === 'failed') {
          clearInterval(interval);
          loadWorkflows();
        }
      } catch (err) {
        console.error(err);
      }
    }, 1500);

    return () => clearInterval(interval);
  }, [showLogsModal, activeRun?.id, activeRun?.status]);

  const handleCreateNew = () => {
    setWfName('New Automation Workflow');
    setWfDesc('Describe your automation pipeline');
    // Start with a trigger node
    setNodes([
      { id: 'node_trigger', type: 'trigger', label: 'Trigger Event', x: 50, y: 150, data: { label: 'Trigger Event' } }
    ]);
    setEdges([]);
    setSelectedNode(null);
    setActiveWorkflow(null);
    setIsBuilding(true);
  };

  const handleEdit = (wf) => {
    setActiveWorkflow(wf);
    setWfName(wf.name);
    setWfDesc(wf.description || '');
    try {
      const parsed = JSON.parse(wf.workflow_json);
      const normalizedNodes = (parsed.nodes || []).map((n) => ({
        ...n,
        label: n.label || n.data?.label || n.id,
        data: n.data || {},
      }));
      setNodes(normalizedNodes);
      setEdges(parsed.edges || []);
    } catch (e) {
      setNodes([{ id: 'node_trigger', type: 'trigger', label: 'Trigger Event', x: 50, y: 150, data: { label: 'Trigger Event' } }]);
      setEdges([]);
    }
    setSelectedNode(null);
    setIsBuilding(true);
  };

  const handleSave = async () => {
    const payload = {
      name: wfName,
      description: wfDesc,
      workflow_json: JSON.stringify({ nodes, edges }),
      status: 'active'
    };

    try {
      if (activeWorkflow) {
        await apiFetch(`/workflows/${activeWorkflow.id}`, {
          method: 'PUT',
          body: JSON.stringify(payload)
        });
      } else {
        await apiFetch('/workflows', {
          method: 'POST',
          body: JSON.stringify(payload)
        });
      }
      setIsBuilding(false);
      loadWorkflows();
    } catch (err) {
      alert(err.message);
    }
  };

  const handleDelete = async (id) => {
    if (!confirm('Are you sure you want to delete this workflow?')) return;
    try {
      await apiFetch(`/workflows/${id}`, { method: 'DELETE' });
      loadWorkflows();
    } catch (err) {
      alert(err.message);
    }
  };

  const handleRun = async (id) => {
    try {
      const run = await apiFetch(`/workflows/${id}/run`, { method: 'POST' });
      setActiveRun(run);
      setLogs([run.logs || 'Initialising run...']);
      setShowLogsModal(true);
    } catch (err) {
      alert(err.message);
    }
  };

  const handleViewHistory = async (wf) => {
    try {
      const runs = await apiFetch(`/workflows/${wf.id}/runs`);
      setHistoryWorkflow(wf);
      setWorkflowRuns(runs);
    } catch (err) {
      alert(err.message);
    }
  };

  const openRunLogs = (run) => {
    setActiveRun(run);
    setLogs(run.logs ? run.logs.split('\n') : ['No logs recorded yet.']);
    setHistoryWorkflow(null);
    setShowLogsModal(true);
  };

  // Node Dragger Handlers
  const handleNodeMouseDown = (e, node) => {
    const canvasRect = canvasRef.current?.getBoundingClientRect();
    dragNodeRef.current = node.id;
    dragOffsetRef.current = {
      x: (canvasRect ? e.clientX - canvasRect.left : e.clientX) - node.x,
      y: (canvasRect ? e.clientY - canvasRect.top : e.clientY) - node.y,
    };
    e.stopPropagation();
  };

  const handleCanvasMouseMove = (e) => {
    if (!dragNodeRef.current) return;
    const canvasRect = e.currentTarget.getBoundingClientRect();

    let newX = (e.clientX - canvasRect.left) - dragOffsetRef.current.x;
    let newY = (e.clientY - canvasRect.top) - dragOffsetRef.current.y;

    // Grid snap (15px)
    newX = Math.round(newX / 15) * 15;
    newY = Math.round(newY / 15) * 15;

    // Dynamic bounds based on actual canvas dimensions
    const maxX = Math.max(200, Math.floor(canvasRect.width - 190));
    const maxY = Math.max(150, Math.floor(canvasRect.height - 100));
    newX = Math.max(10, Math.min(newX, maxX));
    newY = Math.max(10, Math.min(newY, maxY));

    setNodes(prev => prev.map(n => n.id === dragNodeRef.current ? { ...n, x: newX, y: newY } : n));
  };

  const handleCanvasMouseUp = () => {
    dragNodeRef.current = null;
  };

  // Node operations
  const addNode = (type) => {
    const id = `node_${type}_${Date.now().toString().slice(-4)}`;
    let label = '';
    let defaultData = {};

    switch (type) {
      case 'http_request':
        label = 'HTTP Request';
        defaultData = { url: 'https://httpbin.org/get', method: 'GET', headers: '{}', body: '' };
        break;
      case 'llm_prompt':
        label = 'Gemini LLM Prompt';
        defaultData = { prompt: 'Summarise the following: {{node_trigger.payload}}', use_rag: true };
        break;
      case 'delay':
        label = 'Delay';
        defaultData = { seconds: 5 };
        break;
      case 'slack_message':
        label = 'Post to Slack';
        defaultData = { webhook_url: '', message: 'Workflow completed successfully!' };
        break;
      case 'conditional':
        label = 'Branch Condition';
        defaultData = { reference_value: '', comparison_value: '', operator: 'equals' };
        break;
    }

    setNodes(prev => [...prev, {
      id,
      type,
      label,
      x: 300,
      y: 150 + (prev.length * 20) % 150,
      data: { ...defaultData, label }
    }]);
  };

  const deleteNode = (nodeId) => {
    if (nodeId === 'node_trigger') return; // Cannot delete trigger
    setNodes(prev => prev.filter(n => n.id !== nodeId));
    setEdges(prev => prev.filter(e => e.source !== nodeId && e.target !== nodeId));
    if (selectedNode?.id === nodeId) setSelectedNode(null);
  };

  const startConnection = (nodeId) => {
    setConnectionSource(nodeId);
  };

  const completeConnection = (targetId) => {
    if (!connectionSource || connectionSource === targetId) {
      setConnectionSource(null);
      return;
    }
    // Prevent duplicate edges
    const exists = edges.some(e => e.source === connectionSource && e.target === targetId);
    if (!exists) {
      // Only conditional nodes carry branch handles ('true' / 'false')
      const isConditional = nodes.find(n => n.id === connectionSource)?.type === 'conditional';
      let handle = null;
      if (isConditional) {
        const wantsTrue = confirm('Connect as the [TRUE] branch? (Cancel for [FALSE])');
        handle = wantsTrue ? 'true' : 'false';
      }

      setEdges(prev => [...prev, {
        source: connectionSource,
        target: targetId,
        sourceHandle: handle
      }]);
    }
    setConnectionSource(null);
  };

  const formatRunResults = (rawResults) => {
    try {
      return JSON.stringify(JSON.parse(rawResults), null, 2);
    } catch {
      return String(rawResults);
    }
  };

  const extractRunSources = (rawResults) => {
    try {
      const parsed = JSON.parse(rawResults);
      const list = [];
      for (const nodeVal of Object.values(parsed || {})) {
        if (nodeVal && Array.isArray(nodeVal.sources)) {
          list.push(...nodeVal.sources);
        }
      }
      return list;
    } catch {
      return [];
    }
  };

  const removeEdge = (edgeIdx) => {
    setEdges(prev => prev.filter((_, idx) => idx !== edgeIdx));
  };

  const updateNodeData = (field, val) => {
    if (!selectedNode) return;
    const updatedData = { ...selectedNode.data, [field]: val };
    setNodes(prev => prev.map(n => n.id === selectedNode.id ? { ...n, data: updatedData } : n));
    setSelectedNode(prev => ({ ...prev, data: updatedData }));
  };

  const updateNodeLabel = (label) => {
    if (!selectedNode) return;
    setNodes(prev => prev.map(n => n.id === selectedNode.id ? { ...n, label, data: { ...n.data, label } } : n));
    setSelectedNode(prev => ({ ...prev, label, data: { ...prev.data, label } }));
  };

  return (
    <div className="space-y-6 max-w-7xl mx-auto h-full flex flex-col">
      {/* Page Header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-3xl font-extrabold text-white tracking-tight">Workflows</h1>
          <p className="text-zinc-400 mt-2 text-sm">Visual DAG runner optimized for low-resource environments.</p>
        </div>
        {!isBuilding && canEdit && (
          <button
            onClick={handleCreateNew}
            className="flex items-center gap-2 py-2.5 px-4 bg-indigo-600 hover:bg-indigo-500 text-white font-bold rounded-xl text-xs transition-colors shadow-lg shadow-indigo-600/20"
          >
            <Plus className="w-4 h-4" />
            <span>Create Workflow</span>
          </button>
        )}
      </div>

      {/* Editor View */}
      {isBuilding ? (
        <div className="grid grid-cols-1 lg:grid-cols-4 gap-6 h-[600px]">
          {/* Builder Canvas Grid */}
          <div className="lg:col-span-3 glass rounded-2xl relative overflow-hidden flex flex-col">
            
            {/* Canvas Sub Header / Tools */}
            <div className="h-14 border-b border-zinc-800/80 px-6 flex items-center justify-between z-10 bg-zinc-950/40">
              <div className="flex items-center gap-3 flex-1 min-w-0 mr-4">
                <input
                  type="text"
                  value={wfName}
                  onChange={e => setWfName(e.target.value)}
                  placeholder="Workflow name"
                  className="bg-transparent border-b border-transparent hover:border-zinc-700 focus:border-indigo-500 focus:outline-none text-white font-bold text-sm"
                />
                <input
                  type="text"
                  value={wfDesc}
                  onChange={e => setWfDesc(e.target.value)}
                  placeholder="Description..."
                  className="bg-transparent border-b border-transparent hover:border-zinc-700 focus:border-indigo-500 focus:outline-none text-zinc-400 text-xs flex-1 min-w-0"
                />
              </div>
              <div className="flex items-center gap-2">
                <button
                  onClick={() => setIsBuilding(false)}
                  className="p-2 text-zinc-400 hover:text-white"
                  title="Cancel"
                >
                  <X className="w-5 h-5" />
                </button>
                <button
                  onClick={handleSave}
                  className="flex items-center gap-2 py-1.5 px-3 bg-emerald-600 hover:bg-emerald-500 text-white font-bold rounded-lg text-xs"
                >
                  <Save className="w-3.5 h-3.5" />
                  <span>Save</span>
                </button>
              </div>
            </div>

            {/* Toolbox toolbar */}
            <div className="flex items-center gap-2 p-2 bg-zinc-900 border-b border-zinc-800/50 z-10 overflow-x-auto text-[11px] font-bold">
              <span className="text-zinc-500 px-2 uppercase tracking-wider text-[9px]">Add Nodes:</span>
              <button onClick={() => addNode('http_request')} className="px-2.5 py-1 bg-zinc-800 border border-zinc-700/60 rounded text-zinc-300 hover:text-white hover:border-zinc-500">
                + HTTP Request
              </button>
              <button onClick={() => addNode('llm_prompt')} className="px-2.5 py-1 bg-zinc-800 border border-zinc-700/60 rounded text-zinc-300 hover:text-white hover:border-zinc-500">
                + LLM Prompt
              </button>
              <button onClick={() => addNode('delay')} className="px-2.5 py-1 bg-zinc-800 border border-zinc-700/60 rounded text-zinc-300 hover:text-white hover:border-zinc-500">
                + Delay
              </button>
              <button onClick={() => addNode('slack_message')} className="px-2.5 py-1 bg-zinc-800 border border-zinc-700/60 rounded text-zinc-300 hover:text-white hover:border-zinc-500">
                + Slack message
              </button>
              <button onClick={() => addNode('conditional')} className="px-2.5 py-1 bg-zinc-800 border border-zinc-700/60 rounded text-zinc-300 hover:text-white hover:border-zinc-500">
                + Conditional
              </button>
            </div>

            {/* Connection mode indicator */}
            {connectionSource && (
              <div className="absolute top-24 left-4 bg-indigo-600 text-white px-3 py-1 rounded-full text-[10px] font-bold z-10 flex items-center gap-2">
                <span>Click target node to connect from {connectionSource}</span>
                <button
                  type="button"
                  onClick={() => setConnectionSource(null)}
                  className="underline hover:text-zinc-200"
                >
                  Cancel
                </button>
              </div>
            )}

            {/* Canvas Body */}
            <div 
              ref={canvasRef}
              onClick={() => {
                if (connectionSource) setConnectionSource(null);
                setSelectedNode(null);
              }}
              onMouseMove={handleCanvasMouseMove}
              onMouseUp={handleCanvasMouseUp}
              onMouseLeave={handleCanvasMouseUp}
              className="flex-1 bg-[radial-gradient(#1f2937_1px,transparent_1px)] [background-size:16px_16px] relative cursor-crosshair overflow-hidden select-none"
            >
              {/* Connection Edges Canvas SVG layer */}
              <svg className="absolute inset-0 pointer-events-none w-full h-full">
                <defs>
                  <marker id="arrow" viewBox="0 0 10 10" refX="6" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                    <path d="M 0 0 L 10 5 L 0 10 z" fill="#6366f1" />
                  </marker>
                </defs>
                {edges.map((edge, idx) => {
                  const src = nodes.find(n => n.id === edge.source);
                  const tgt = nodes.find(n => n.id === edge.target);
                  if (!src || !tgt) return null;

                  // Middle-right of source, middle-left of target
                  const x1 = src.x + 180;
                  const y1 = src.y + 45;
                  const x2 = tgt.x;
                  const y2 = tgt.y + 45;

                  const dx = Math.abs(x2 - x1) * 0.4;
                  const path = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;

                  return (
                    <g key={idx} className="group pointer-events-auto cursor-pointer" onClick={() => removeEdge(idx)}>
                      <path 
                        d={path} 
                        stroke="#4f46e5" 
                        strokeWidth="3" 
                        fill="none" 
                        markerEnd="url(#arrow)"
                        className="transition-colors group-hover:stroke-red-500" 
                      />
                      <title>Click to delete connection</title>
                      {edge.sourceHandle && (
                        <text 
                          x={x1 + 30} 
                          y={y1 + (y2 - y1) / 2 - 5} 
                          fill="#818cf8" 
                          fontSize="9" 
                          fontWeight="bold"
                          className="bg-zinc-950"
                        >
                          {edge.sourceHandle.toUpperCase()}
                        </text>
                      )}
                    </g>
                  );
                })}
              </svg>

              {/* Nodes Layer */}
              {nodes.map(node => {
                const isSelected = selectedNode?.id === node.id;
                const isConnecting = connectionSource === node.id;

                return (
                  <div
                    key={node.id}
                    style={{ left: `${node.x}px`, top: `${node.y}px` }}
                    onClick={(e) => {
                      setSelectedNode(node);
                      e.stopPropagation();
                    }}
                    className={`absolute w-44 bg-zinc-950/90 border rounded-xl shadow-2xl flex flex-col z-10 transition-shadow ${
                      isSelected ? 'border-indigo-500 glow-indigo' : 'border-zinc-800'
                    }`}
                  >
                    {/* Node Header */}
                    <div 
                      onMouseDown={(e) => handleNodeMouseDown(e, node)}
                      className="px-3 py-2 border-b border-zinc-800/80 bg-zinc-900/60 rounded-t-xl cursor-grab active:cursor-grabbing flex items-center justify-between text-[11px] font-bold text-white select-none"
                    >
                      <span className="truncate">{node.label}</span>
                      <div className="flex items-center gap-1.5 shrink-0 ml-1">
                        <button 
                          onClick={(e) => { startConnection(node.id); e.stopPropagation(); }} 
                          className="text-indigo-400 hover:text-white"
                          title="Connect to other node"
                        >
                          <Layers className="w-3.5 h-3.5" />
                        </button>
                        {node.id !== 'node_trigger' && (
                          <button 
                            onClick={(e) => { deleteNode(node.id); e.stopPropagation(); }} 
                            className="text-zinc-500 hover:text-red-400"
                            title="Delete Node"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        )}
                      </div>
                    </div>

                    {/* Node Body details */}
                    <div 
                      onClick={(e) => {
                        if (connectionSource) {
                          completeConnection(node.id);
                          e.stopPropagation();
                        }
                      }}
                      className={`p-3 text-[10px] text-zinc-400 space-y-1 min-h-12 flex flex-col justify-center ${
                        connectionSource && connectionSource !== node.id ? 'hover:bg-indigo-600/10 cursor-pointer' : ''
                      }`}
                    >
                      <p className="font-mono text-zinc-500 break-all">{node.id}</p>
                      {node.type === 'http_request' && (
                        <p className="text-white font-semibold">{node.data.method} <span className="text-zinc-500">{node.data.url?.slice(0, 15)}...</span></p>
                      )}
                      {node.type === 'llm_prompt' && (
                        <p className="italic text-zinc-500">"{node.data.prompt?.slice(0, 20)}..."</p>
                      )}
                      {node.type === 'delay' && (
                        <p className="text-white font-semibold">{node.data.seconds} seconds</p>
                      )}
                      {node.type === 'conditional' && (
                        <p className="text-indigo-400 font-semibold">{node.data.operator}</p>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </div>

          {/* Configuration Side Panel */}
          <div className="glass rounded-2xl p-5 overflow-y-auto flex flex-col gap-4">
            <h3 className="text-sm font-bold text-white flex items-center gap-2 border-b border-zinc-800 pb-3">
              <Settings className="w-4 h-4 text-indigo-400" />
              <span>Node Parameters</span>
            </h3>

            {selectedNode ? (
              <div className="space-y-4 text-xs">
                <div>
                  <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Node Label</label>
                  <input
                    type="text"
                    value={selectedNode.label}
                    onChange={e => updateNodeLabel(e.target.value)}
                    className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white font-semibold"
                  />
                </div>

                {selectedNode.type === 'http_request' && (
                  <>
                    <div>
                      <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Method</label>
                      <select 
                        value={selectedNode.data.method} 
                        onChange={e => updateNodeData('method', e.target.value)}
                        className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white focus:outline-none"
                      >
                        <option value="GET">GET</option>
                        <option value="POST">POST</option>
                        <option value="PUT">PUT</option>
                        <option value="PATCH">PATCH</option>
                        <option value="DELETE">DELETE</option>
                      </select>
                    </div>
                    <div>
                      <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">URL</label>
                      <input 
                        type="text" 
                        value={selectedNode.data.url} 
                        onChange={e => updateNodeData('url', e.target.value)}
                        className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white font-mono"
                      />
                    </div>
                    <div>
                      <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Headers (JSON)</label>
                      <textarea 
                        rows="3" 
                        value={selectedNode.data.headers} 
                        onChange={e => updateNodeData('headers', e.target.value)}
                        className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white font-mono"
                      />
                    </div>
                    {['POST', 'PUT', 'PATCH', 'DELETE'].includes(selectedNode.data.method) && (
                      <div>
                        <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Request Body</label>
                        <textarea 
                          rows="3" 
                          value={selectedNode.data.body} 
                          onChange={e => updateNodeData('body', e.target.value)}
                          className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white font-mono"
                        />
                      </div>
                    )}
                  </>
                )}

                {selectedNode.type === 'llm_prompt' && (
                  <div className="space-y-3">
                    <div>
                      <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Prompt Template</label>
                      <textarea 
                        rows="6" 
                        value={selectedNode.data.prompt} 
                        onChange={e => updateNodeData('prompt', e.target.value)}
                        placeholder="Enter prompt. You can use {{node_id.output}} to reference variables."
                        className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white leading-relaxed"
                      />
                    </div>
                    <label className="flex items-center gap-2 text-[11px] text-zinc-300 cursor-pointer select-none">
                      <input
                        type="checkbox"
                        checked={selectedNode.data.use_rag !== false}
                        onChange={e => updateNodeData('use_rag', e.target.checked)}
                        className="rounded border-zinc-700 bg-zinc-900 text-indigo-500 focus:ring-0"
                      />
                      <span>Use Organization Knowledge Base (RAG)</span>
                    </label>
                  </div>
                )}

                {selectedNode.type === 'delay' && (
                  <div>
                    <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Wait Duration (Seconds)</label>
                    <input 
                      type="number" 
                      min="0"
                      value={selectedNode.data.seconds ?? 0} 
                      onChange={e => {
                        const parsed = parseInt(e.target.value, 10);
                        updateNodeData('seconds', Number.isNaN(parsed) ? 0 : Math.max(0, parsed));
                      }}
                      className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white font-mono"
                    />
                  </div>
                )}

                {selectedNode.type === 'slack_message' && (
                  <>
                    <div>
                      <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Slack Webhook URL</label>
                      <input 
                        type="text" 
                        value={selectedNode.data.webhook_url} 
                        onChange={e => updateNodeData('webhook_url', e.target.value)}
                        className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white font-mono"
                      />
                    </div>
                    <div>
                      <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Message Template</label>
                      <textarea 
                        rows="4" 
                        value={selectedNode.data.message} 
                        onChange={e => updateNodeData('message', e.target.value)}
                        className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white"
                      />
                    </div>
                  </>
                )}

                {selectedNode.type === 'conditional' && (
                  <>
                    <div>
                      <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Reference Value</label>
                      <input 
                        type="text" 
                        value={selectedNode.data.reference_value} 
                        onChange={e => updateNodeData('reference_value', e.target.value)}
                        placeholder="e.g. {{node_llm.text}}"
                        className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white"
                      />
                    </div>
                    <div>
                      <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Operator</label>
                      <select 
                        value={selectedNode.data.operator} 
                        onChange={e => updateNodeData('operator', e.target.value)}
                        className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white"
                      >
                        <option value="equals">Equals</option>
                        <option value="not_equals">Not Equals</option>
                        <option value="contains">Contains</option>
                        <option value="not_contains">Does Not Contain</option>
                        <option value="greater_than">Greater Than</option>
                        <option value="less_than">Less Than</option>
                        <option value="regex">Regex Match</option>
                      </select>
                    </div>
                    <div>
                      <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Comparison Value</label>
                      <input 
                        type="text" 
                        value={selectedNode.data.comparison_value} 
                        onChange={e => updateNodeData('comparison_value', e.target.value)}
                        className="w-full bg-zinc-900 border border-zinc-800 rounded p-2 text-white"
                      />
                    </div>
                  </>
                )}

              </div>
            ) : (
              <p className="text-zinc-500 text-xs text-center py-12">Click a node on the canvas to configure parameters</p>
            )}
          </div>
        </div>
      ) : (
        /* Workflows Grid list */
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
          {workflows.length === 0 ? (
            <div className="col-span-full glass p-12 text-center rounded-2xl">
              <GitBranch className="w-12 h-12 text-zinc-600 mx-auto mb-4" />
              <h3 className="text-white font-bold">No Workflows Configured</h3>
              <p className="text-zinc-500 text-xs mt-1">Create your first DAG-based AI automation sequence.</p>
              {canEdit && (
                <button 
                  onClick={handleCreateNew}
                  className="mt-6 px-4 py-2 bg-indigo-600 hover:bg-indigo-500 text-white font-bold rounded-xl text-xs"
                >
                  Get Started
                </button>
              )}
            </div>
          ) : (
            workflows.map(wf => (
              <div key={wf.id} className="glass glass-hover p-6 rounded-2xl flex flex-col justify-between min-h-[180px]">
                <div>
                  <div className="flex items-start justify-between">
                    <h3 className="text-base font-extrabold text-white">{wf.name}</h3>
                    <span className="px-2 py-0.5 rounded-full font-bold text-[9px] uppercase bg-emerald-500/10 border border-emerald-500/20 text-emerald-400">
                      {wf.status}
                    </span>
                  </div>
                  <p className="text-xs text-zinc-400 mt-2 line-clamp-2">{wf.description || 'No description provided'}</p>
                </div>

                <div className="flex items-center justify-between border-t border-zinc-800/80 pt-4 mt-6">
                  <div className="flex items-center gap-1">
                    {canDelete && (
                      <button 
                        onClick={() => handleDelete(wf.id)}
                        className="text-zinc-500 hover:text-red-400 p-1.5"
                        title="Delete Workflow"
                      >
                        <Trash2 className="w-4 h-4" />
                      </button>
                    )}
                    <button
                      onClick={() => handleViewHistory(wf)}
                      className="text-zinc-400 hover:text-white p-1.5 flex items-center gap-1 text-xs"
                      title="Run History"
                    >
                      <Clock className="w-4 h-4" />
                      <span>Runs</span>
                    </button>
                  </div>

                  <div className="flex items-center gap-2">
                    {canEdit && (
                      <>
                        <button 
                          onClick={() => handleEdit(wf)}
                          className="px-3 py-1.5 bg-zinc-900 border border-zinc-800 hover:bg-zinc-800 text-white font-bold rounded-lg text-xs"
                        >
                          Configure
                        </button>
                        <button 
                          onClick={() => handleRun(wf.id)}
                          className="flex items-center gap-1.5 px-3 py-1.5 bg-indigo-600 hover:bg-indigo-500 text-white font-bold rounded-lg text-xs"
                        >
                          <Play className="w-3 h-3 fill-current" />
                          <span>Execute</span>
                        </button>
                      </>
                    )}
                  </div>
                </div>
              </div>
            ))
          )}
        </div>
      )}

      {/* Workflow Run History Modal */}
      {historyWorkflow && (
        <div className="fixed inset-0 bg-black/60 backdrop-blur-sm z-50 flex items-center justify-center p-4">
          <div className="w-full max-w-2xl glass rounded-2xl flex flex-col max-h-[500px] shadow-2xl">
            <div className="h-14 border-b border-zinc-800/80 px-6 flex items-center justify-between">
              <span className="text-sm font-bold text-white">Run History — {historyWorkflow.name}</span>
              <button onClick={() => setHistoryWorkflow(null)} className="text-zinc-400 hover:text-white">
                <X className="w-5 h-5" />
              </button>
            </div>
            <div className="p-6 overflow-y-auto space-y-2">
              {workflowRuns.length === 0 ? (
                <p className="text-xs text-zinc-500 text-center py-8">No runs recorded for this workflow yet.</p>
              ) : (
                workflowRuns.map((run) => (
                  <div key={run.id} className="flex items-center justify-between p-3 bg-zinc-950/40 border border-zinc-800 rounded-xl text-xs">
                    <div>
                      <span className="text-white font-bold">Run #{run.id}</span>
                      <span className="text-zinc-500 ml-3">{parseUtcDate(run.started_at).toLocaleString()}</span>
                    </div>
                    <div className="flex items-center gap-3">
                      <span className={`px-2 py-0.5 rounded-full font-bold text-[9px] uppercase border ${
                        run.status === 'completed' ? 'bg-emerald-500/10 border-emerald-500/20 text-emerald-400' :
                        run.status === 'running' ? 'bg-indigo-500/10 border-indigo-500/20 text-indigo-400' :
                        'bg-red-500/10 border-red-500/20 text-red-400'
                      }`}>{run.status}</span>
                      <button
                        onClick={() => openRunLogs(run)}
                        className="text-indigo-400 hover:text-indigo-300 font-bold"
                      >
                        View Logs
                      </button>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}

      {/* Logs View Modal */}
      {showLogsModal && activeRun && (
        <div className="fixed inset-0 bg-black/60 backdrop-blur-sm z-50 flex items-center justify-center p-4">
          <div className="w-full max-w-3xl glass rounded-2xl flex flex-col h-[550px] shadow-2xl relative glow-indigo">
            
            {/* Modal Header */}
            <div className="h-14 border-b border-zinc-800/80 px-6 flex items-center justify-between">
              <div className="flex items-center gap-3">
                <Terminal className="w-5 h-5 text-indigo-400" />
                <span className="text-sm font-bold text-white">Execution Console — Run #{activeRun.id}</span>
                <span className={`px-2 py-0.5 rounded-full font-bold text-[9px] uppercase border ${
                  activeRun.status === 'completed' ? 'bg-emerald-500/10 border-emerald-500/20 text-emerald-400' :
                  activeRun.status === 'running' ? 'bg-indigo-500/10 border-indigo-500/20 text-indigo-400 animate-pulse' :
                  'bg-red-500/10 border-red-500/20 text-red-400'
                }`}>
                  {activeRun.status}
                </span>
              </div>
              <button 
                onClick={() => setShowLogsModal(false)}
                className="text-zinc-400 hover:text-white"
              >
                <X className="w-5 h-5" />
              </button>
            </div>

            {/* Logs Screen */}
            <div className="flex-1 bg-zinc-950 p-6 overflow-y-auto font-mono text-xs text-zinc-300 space-y-2 leading-relaxed">
              {logs.map((line, idx) => {
                let color = 'text-zinc-300';
                if (line.includes('ERROR') || line.includes('failure')) color = 'text-red-400 font-bold';
                else if (line.includes('completed successfully')) color = 'text-emerald-400';
                else if (line.includes('Running node')) color = 'text-indigo-400 font-semibold';
                return <p key={idx} className={color}>{line}</p>;
              })}
            </div>
            
            {/* Run Output (JSON Results if completed) */}
            {activeRun.status === 'completed' && activeRun.results && (
              <div className="p-4 border-t border-zinc-800 bg-zinc-900/40 space-y-2">
                {extractRunSources(activeRun.results).length > 0 && (
                  <div>
                    <h4 className="text-[10px] font-semibold text-zinc-500 uppercase tracking-wider mb-1.5">RAG Sources</h4>
                    <div className="flex flex-wrap gap-1.5">
                      {extractRunSources(activeRun.results).map((src, idx) => (
                        <span
                          key={`${src.document_id}-${src.chunk_id || idx}`}
                          className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full bg-indigo-500/10 border border-indigo-500/25 text-[10px] text-indigo-300"
                        >
                          <span className="truncate max-w-[160px]">{src.file_name}</span>
                          {typeof src.similarity === 'number' && (
                            <span className="text-indigo-400/80 font-mono">
                              {Math.round(src.similarity * 100)}%
                            </span>
                          )}
                        </span>
                      ))}
                    </div>
                  </div>
                )}
                <div>
                  <h4 className="text-[10px] font-semibold text-zinc-500 uppercase tracking-wider mb-2">Final Output Variables</h4>
                  <pre className="bg-zinc-950/60 p-3 rounded-lg border border-zinc-800 text-[10px] text-indigo-300 overflow-x-auto font-mono max-h-24">
                    {formatRunResults(activeRun.results)}
                  </pre>
                </div>
              </div>
            )}
          </div>
        </div>
      )}

    </div>
  );
}
