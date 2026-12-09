import React, { useState, useEffect } from 'react';
import { parseUtcDate } from '../config.js';
import { 
  GitBranch, BrainCircuit, FileText, Cpu, HardDrive, CheckCircle2, 
  Clock, ArrowUpRight, Play, Server, Layers
} from 'lucide-react';

export function HomeView({ apiFetch, user, setCurrentView, onViewRun }) {
  const [stats, setStats] = useState({
    workflows: 0,
    runs: 0,
    files: 0,
    tasks: 0,
  });
  const [recentRuns, setRecentRuns] = useState([]);
  const [obsMetrics, setObsMetrics] = useState({
    request_count: 0,
    error_count: 0,
    avg_response_time_ms: 0,
  });
  const [loading, setLoading] = useState(true);

  const loadDashboardData = async () => {
    try {
      const [workflows, recentRunsRes, files, tasks, metrics] = await Promise.all([
        apiFetch('/workflows'),
        apiFetch('/workflows/runs/recent?limit=5'),
        apiFetch('/files'),
        apiFetch('/agents/tasks'),
        apiFetch('/observability/metrics').catch(() => ({
          request_count: 0,
          error_count: 0,
          avg_response_time_ms: 0,
        })),
      ]);

      setStats({
        workflows: workflows.length,
        runs: recentRunsRes.total ?? (recentRunsRes.runs ? recentRunsRes.runs.length : 0),
        files: files.length,
        tasks: tasks.length,
      });
      setRecentRuns(recentRunsRes.runs || []);
      setObsMetrics(metrics);
    } catch (err) {
      console.error(err);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadDashboardData();
  }, []);

  const systemMetrics = [
    {
      name: 'API Requests Served',
      value: `${obsMetrics.request_count ?? 0}`,
      desc: 'Live in-process counter',
      icon: Server,
      color: 'text-emerald-400',
    },
    {
      name: 'Average Latency',
      value: `${Number(obsMetrics.avg_response_time_ms || 0).toFixed(1)} ms`,
      desc: 'Rolling request processing time',
      icon: Cpu,
      color: 'text-sky-400',
    },
    {
      name: 'Unhandled Errors',
      value: `${obsMetrics.error_count ?? 0}`,
      desc: 'Backend middleware exceptions',
      icon: Layers,
      color: 'text-indigo-400',
    },
  ];

  if (loading) {
    return (
      <div className="space-y-6">
        <div className="h-10 bg-zinc-800/40 rounded-lg w-1/4 shimmer relative overflow-hidden"></div>
        <div className="grid grid-cols-1 md:grid-cols-4 gap-6">
          {[...Array(4)].map((_, i) => (
            <div key={i} className="h-28 bg-zinc-800/40 rounded-xl shimmer relative overflow-hidden"></div>
          ))}
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-8 max-w-7xl mx-auto">
      {/* Header */}
      <div>
        <h1 className="text-3xl font-extrabold text-white tracking-tight">Overview</h1>
        <p className="text-zinc-400 mt-2 text-sm">Real-time status of your lightweight workflow orchestrator.</p>
      </div>

      {/* Stats Grid */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-6">
        <div className="glass glass-hover p-6 rounded-2xl flex items-center justify-between">
          <div>
            <p className="text-xs font-semibold uppercase tracking-wider text-zinc-500">Workflows</p>
            <h3 className="text-3xl font-extrabold text-white mt-2">{stats.workflows}</h3>
          </div>
          <div className="bg-indigo-500/10 p-3.5 rounded-xl text-indigo-400">
            <GitBranch className="w-6 h-6" />
          </div>
        </div>

        <div className="glass glass-hover p-6 rounded-2xl flex items-center justify-between">
          <div>
            <p className="text-xs font-semibold uppercase tracking-wider text-zinc-500">DAG Executions</p>
            <h3 className="text-3xl font-extrabold text-white mt-2">{stats.runs}</h3>
          </div>
          <div className="bg-violet-500/10 p-3.5 rounded-xl text-violet-400">
            <Play className="w-6 h-6" />
          </div>
        </div>

        <div className="glass glass-hover p-6 rounded-2xl flex items-center justify-between">
          <div>
            <p className="text-xs font-semibold uppercase tracking-wider text-zinc-500">Indexed Files</p>
            <h3 className="text-3xl font-extrabold text-white mt-2">{stats.files}</h3>
          </div>
          <div className="bg-emerald-500/10 p-3.5 rounded-xl text-emerald-400">
            <FileText className="w-6 h-6" />
          </div>
        </div>

        <div className="glass glass-hover p-6 rounded-2xl flex items-center justify-between">
          <div>
            <p className="text-xs font-semibold uppercase tracking-wider text-zinc-500">Research Tasks</p>
            <h3 className="text-3xl font-extrabold text-white mt-2">{stats.tasks}</h3>
          </div>
          <div className="bg-amber-500/10 p-3.5 rounded-xl text-amber-400">
            <BrainCircuit className="w-6 h-6" />
          </div>
        </div>
      </div>

      {/* Main split */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-8">
        
        {/* Recent runs list */}
        <div className="glass p-6 rounded-2xl lg:col-span-2 space-y-4">
          <div className="flex items-center justify-between">
            <h3 className="text-lg font-bold text-white">Recent DAG Runs</h3>
            <button 
              onClick={() => setCurrentView('workflows')}
              className="text-indigo-400 hover:text-indigo-300 text-xs font-semibold inline-flex items-center gap-1"
            >
              Manage Workflows
              <ArrowUpRight className="w-3.5 h-3.5" />
            </button>
          </div>

          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs border-collapse">
              <thead>
                <tr className="border-b border-zinc-800 text-zinc-500 font-semibold uppercase tracking-wider">
                  <th className="py-3 pr-4">Run ID</th>
                  <th className="py-3 px-4">Status</th>
                  <th className="py-3 px-4">Started</th>
                  <th className="py-3 pl-4 text-right">Action</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-800/60 font-medium">
                {recentRuns.length === 0 ? (
                  <tr>
                    <td colSpan={4} className="py-8 text-center text-zinc-500">No workflow runs recorded yet.</td>
                  </tr>
                ) : (
                  recentRuns.map(run => (
                    <tr key={run.id} className="hover:bg-zinc-800/10">
                      <td className="py-3.5 pr-4 text-white">Run #{run.id}</td>
                      <td className="py-3.5 px-4">
                        <span className={`px-2 py-0.5 rounded-full font-bold text-[10px] uppercase border ${
                          run.status === 'completed' ? 'bg-emerald-500/10 border-emerald-500/20 text-emerald-400' :
                          run.status === 'running' ? 'bg-indigo-500/10 border-indigo-500/20 text-indigo-400 animate-pulse' :
                          run.status === 'failed' ? 'bg-red-500/10 border-red-500/20 text-red-400' :
                          'bg-zinc-500/10 border-zinc-500/20 text-zinc-400'
                        }`}>
                          {run.status}
                        </span>
                      </td>
                      <td className="py-3.5 px-4 text-zinc-400">
                        {parseUtcDate(run.started_at).toLocaleString()}
                      </td>
                      <td className="py-3.5 pl-4 text-right">
                        <button 
                          onClick={() => onViewRun ? onViewRun(run.id) : setCurrentView('workflows')}
                          className="text-indigo-400 hover:text-indigo-300 font-bold"
                        >
                          View Logs
                        </button>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Optimisation Specs */}
        <div className="glass p-6 rounded-2xl space-y-6">
          <div>
            <h3 className="text-lg font-bold text-white">Hardware Profiling</h3>
            <p className="text-xs text-zinc-400 mt-1">Resource benchmarks optimized for i3-level specs.</p>
          </div>

          <div className="space-y-4">
            {systemMetrics.map((metric, idx) => {
              const Icon = metric.icon;
              return (
                <div key={idx} className="flex items-center gap-4 p-3 bg-zinc-950/20 rounded-xl border border-zinc-800/50">
                  <div className={`p-2.5 rounded-lg bg-zinc-900 border border-zinc-800 ${metric.color}`}>
                    <Icon className="w-5 h-5" />
                  </div>
                  <div>
                    <p className="text-xs font-semibold text-white">{metric.name}</p>
                    <p className="text-sm font-bold text-zinc-300 mt-0.5">{metric.value}</p>
                    <p className="text-[10px] text-zinc-500 mt-0.5">{metric.desc}</p>
                  </div>
                </div>
              );
            })}
          </div>

          {/* Quick shortcuts */}
          <div className="pt-4 border-t border-zinc-800/80">
            <h4 className="text-xs font-semibold text-zinc-400 uppercase tracking-wider mb-3">Quick Actions</h4>
            <div className="grid grid-cols-2 gap-2 text-center text-xs font-bold text-white">
              <button 
                onClick={() => setCurrentView('workflows')}
                className="p-2.5 bg-indigo-600 hover:bg-indigo-500 rounded-lg transition-colors"
              >
                + New Workflow
              </button>
              <button 
                onClick={() => setCurrentView('research')}
                className="p-2.5 bg-zinc-800 hover:bg-zinc-700 border border-zinc-700/50 rounded-lg transition-colors"
              >
                Launch Research
              </button>
            </div>
          </div>

        </div>

      </div>
    </div>
  );
}
