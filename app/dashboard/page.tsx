'use client';

import { useEffect, useState, useCallback } from 'react';
import {
  analyzePr,
  analyzeDiff,
  getRun,
  listRuns,
  getFinding,
  type DriftReport,
  type DriftFinding,
} from '@/lib/terminal/api';

type View = 'start' | 'runs' | 'runDetail' | 'findingDetail';

interface RunRow {
  run_id: string;
  status: string;
  progress: number;
  repo_name: string;
  pr_number?: number | null;
  created_at: string;
  total_findings: number;
}

export default function DashboardPage() {
  const [view, setView] = useState<View>('start');
  const [runs, setRuns] = useState<RunRow[]>([]);
  const [currentRun, setCurrentRun] = useState<RunRow | null>(null);
  const [report, setReport] = useState<DriftReport | null>(null);
  const [currentFinding, setCurrentFinding] = useState<{
    finding: DriftFinding;
    code_diff_hunk: string;
    doc_sentence: string;
    doc_line_number: number;
  } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pollTimer, setPollTimer] = useState<ReturnType<typeof setInterval> | null>(null);

  // ---- Polling ----
  const pollRun = useCallback(
    async (runId: string) => {
      let attempts = 0;
      const maxAttempts = 200;
      const timer = setInterval(async () => {
        attempts += 1;
        try {
          const run = await getRun(runId);
          if (run.status === 'completed') {
            clearInterval(timer);
            setReport(run.report ?? null);
            setCurrentRun((cr) =>
              cr
                ? { ...cr, status: 'completed', progress: 100, total_findings: run.report?.findings.length ?? 0 }
                : null
            );
          } else if (run.status === 'failed') {
            clearInterval(timer);
            setError(run.error_message || 'Run failed');
            setCurrentRun((cr) => (cr ? { ...cr, status: 'failed' } : null));
          } else {
            setCurrentRun((cr) => (cr ? { ...cr, status: run.status, progress: run.progress } : null));
            if (attempts >= maxAttempts) {
              clearInterval(timer);
              setError('Polling timed out');
            }
          }
        } catch (err: any) {
          clearInterval(timer);
          setError(err.message || 'Failed to poll run');
        }
      }, 1500);
      setPollTimer(timer);
    },
    []
  );

  // ---- Start view handlers ----
  const handleAnalyzePr = useCallback(
    async (e: React.FormEvent<HTMLFormElement>) => {
      e.preventDefault();
      setError(null);
      setLoading(true);
      try {
        const form = new FormData(e.currentTarget);
        const repoUrl = form.get('repoUrl') as string;
        const prNumber = Number(form.get('prNumber'));
        const { run_id } = await analyzePr(repoUrl, prNumber);
        setLoading(false);
        setView('runDetail');
        setCurrentRun({
          run_id,
          status: 'queued',
          progress: 0,
          repo_name: repoUrl,
          pr_number: prNumber,
          created_at: new Date().toISOString(),
          total_findings: 0,
        } as RunRow);
        pollRun(run_id);
      } catch (err: any) {
        setError(err.message || 'Analysis failed');
        setLoading(false);
      }
    },
    [pollRun]
  );

  const handleAnalyzeDiff = useCallback(
    async (e: React.FormEvent<HTMLFormElement>) => {
      e.preventDefault();
      setError(null);
      setLoading(true);
      try {
        const form = new FormData(e.currentTarget);
        const diffText = form.get('diffText') as string;
        const docsRaw = form.get('docsJson') as string;
        const docs = docsRaw ? JSON.parse(docsRaw) : [];
        const res = await analyzeDiff(diffText, docs);
        setLoading(false);
        setView('runDetail');
        setCurrentRun({
          run_id: res.run_id,
          status: res.status,
          progress: 100,
          repo_name: 'playground',
          pr_number: null,
          created_at: new Date().toISOString(),
          total_findings: res.findings_count,
        } as RunRow);
        if (res.report) setReport(res.report);
      } catch (err: any) {
        setError(err.message || 'Diff analysis failed');
        setLoading(false);
      }
    },
    []
  );

  useEffect(() => {
    return () => {
      if (pollTimer) clearInterval(pollTimer);
    };
  }, [pollTimer]);

  const loadRuns = useCallback(async () => {
    try {
      const data = await listRuns(50);
      const rows: RunRow[] = (data.runs || []).map((r: any) => ({
        run_id: r.run_id,
        status: r.status,
        progress: r.progress ?? 0,
        repo_name: r.repo_name || 'unknown',
        pr_number: r.pr_number ?? null,
        created_at: r.created_at || '',
        total_findings: r.total_findings ?? 0,
      }));
      setRuns(rows);
    } catch (err: any) {
      setError(err.message || 'Failed to load runs');
    }
  }, []);

  useEffect(() => {
    if (view === 'runs') loadRuns();
  }, [view, loadRuns]);

  const openRun = useCallback((runId: string) => {
    setError(null);
    setView('runDetail');
    const existing = runs.find((r) => r.run_id === runId);
    if (existing) {
      setCurrentRun(existing);
      if (existing.status === 'completed') {
        getRun(runId).then((run) => setReport(run.report ?? null));
      } else {
        pollRun(runId);
      }
    } else {
      getRun(runId).then((run) => {
        setCurrentRun({
          run_id: run.run_id,
          status: run.status,
          progress: run.progress,
          repo_name: run.report?.repo_name || 'unknown',
          pr_number: run.report?.pr_number ?? null,
          created_at: new Date().toISOString(),
          total_findings: run.report?.findings.length ?? 0,
        } as RunRow);
        if (run.status === 'completed') setReport(run.report ?? null);
        else pollRun(runId);
      });
    }
  }, [runs, pollRun]);

  const openFinding = useCallback(
    async (runId: string, findingId: string) => {
      setError(null);
      setLoading(true);
      try {
        const d = await getFinding(runId, findingId);
        setCurrentFinding(d);
        setView('findingDetail');
      } catch (err: any) {
        setError(err.message || 'Finding not found');
      } finally {
        setLoading(false);
      }
    },
    []
  );

  const severityColor = (sev: string) => {
    switch (sev?.toLowerCase()) {
      case 'critical':
      case 'high': return 'text-red-600';
      case 'medium': return 'text-amber-600';
      default: return 'text-blue-600';
    }
  };

  const driftTypeBadge = (t: string) => {
    switch (t?.toLowerCase()) {
      case 'renamed_flag': return 'bg-purple-100 text-purple-800';
      case 'incorrect_default': return 'bg-orange-100 text-orange-800';
      case 'removed_feature': return 'bg-red-100 text-red-800';
      default: return 'bg-slate-100 text-slate-800';
    }
  };

  return (
    <div className="min-h-screen bg-slate-50 text-slate-900 font-mono antialiased">
      <nav className="border-b bg-white px-6 py-4 flex items-center justify-between shadow-sm">
        <div className="flex items-center gap-2">
          <span className="text-green-600 font-bold text-lg">DOCSDRIVE</span>
          <span className="text-xs text-slate-500">· dashboard</span>
        </div>
        <div className="flex items-center gap-3">
          <button
            onClick={() => { setView('start'); setReport(null); setCurrentFinding(null); }}
            className="px-3 py-1.5 text-xs border border-slate-300 rounded hover:bg-slate-100 transition"
          >
            New Analysis
          </button>
          <button
            onClick={() => setView('runs')}
            className={`px-3 py-1.5 text-xs border rounded hover:bg-slate-100 transition ${view === 'runs' ? 'bg-slate-200 border-slate-400' : 'border-slate-300'}`}
          >
            Runs
          </button>
          <a
            href="/terminal"
            className="px-3 py-1.5 text-xs border border-slate-300 rounded hover:bg-slate-100 transition"
            target="_blank"
            rel="noopener noreferrer"
          >
            Terminal
          </a>
        </div>
      </nav>

      <main className="max-w-6xl mx-auto p-6 space-y-6">
        {error && (
          <div className="bg-red-50 border border-red-200 text-red-800 px-4 py-3 rounded text-sm">
            {error}
          </div>
        )}

        {/* ---------- START ---------- */}
        {view === 'start' && (
          <section className="grid grid-cols-1 lg:grid-cols-2 gap-8">
            <div className="bg-white p-6 border rounded-xl shadow-sm">
              <h2 className="text-lg font-bold mb-4">Analyze Pull Request</h2>
              <p className="text-sm text-slate-500 mb-4">
                Detect documentation drift in a GitHub PR. The backend clones the
                repo, diffs the commits, and flags stale doc sentences.
              </p>
              <form onSubmit={handleAnalyzePr} className="space-y-3">
                <div>
                  <label className="block text-xs font-semibold text-slate-600 mb-1">Repository URL</label>
                  <input
                    name="repoUrl"
                    type="text"
                    className="w-full border border-slate-300 rounded px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-green-500"
                    placeholder="https://github.com/owner/repo"
                    required
                  />
                </div>
                <div>
                  <label className="block text-xs font-semibold text-slate-600 mb-1">PR Number</label>
                  <input
                    name="prNumber"
                    type="number"
                    className="w-full border border-slate-300 rounded px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-green-500"
                    placeholder="e.g. 42"
                    required
                  />
                </div>
                <button
                  disabled={loading}
                  className="w-full bg-green-600 hover:bg-green-700 text-white px-4 py-2 rounded text-sm font-medium disabled:opacity-50"
                >
                  {loading ? 'Analyzing…' : 'Start Analysis'}
                </button>
              </form>
            </div>

            <div className="bg-white p-6 border rounded-xl shadow-sm">
              <h2 className="text-lg font-bold mb-4">Playground (Raw Diff)</h2>
              <p className="text-sm text-slate-500 mb-4">
                Paste a git diff and docs JSON to run the pipeline without a repo.
              </p>
              <form onSubmit={handleAnalyzeDiff} className="space-y-3">
                <div>
                  <label className="block text-xs font-semibold text-slate-600 mb-1">Git Diff</label>
                  <textarea
                    name="diffText"
                    rows={6}
                    className="w-full border border-slate-300 rounded px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-green-500"
                    placeholder="diff --git a/cli.py b/cli.py..."
                    required
                  />
                </div>
                <div>
                  <label className="block text-xs font-semibold text-slate-600 mb-1">Docs (JSON)</label>
                  <textarea
                    name="docsJson"
                    rows={4}
                    className="w-full border border-slate-300 rounded px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-green-500"
                    placeholder='{"README.md": "..." }'
                  />
                </div>
                <button
                  disabled={loading}
                  className="w-full bg-slate-800 hover:bg-slate-900 text-white px-4 py-2 rounded text-sm font-medium disabled:opacity-50"
                >
                  {loading ? 'Running…' : 'Analyze Diff'}
                </button>
              </form>
            </div>
          </section>
        )}

        {/* ---------- RUNS LIST ---------- */}
        {view === 'runs' && (
          <section>
            <div className="flex items-center justify-between mb-4">
              <h2 className="text-lg font-bold">Analysis Runs</h2>
              <button
                onClick={loadRuns}
                className="text-xs border border-slate-300 px-3 py-1 rounded hover:bg-slate-100"
              >
                Refresh
              </button>
            </div>
            <div className="bg-white border rounded-xl shadow-sm overflow-hidden">
              <table className="w-full text-left text-sm">
                <thead className="bg-slate-100">
                  <tr>
                    <th className="px-4 py-3 font-semibold text-slate-600">Run ID</th>
                    <th className="px-4 py-3 font-semibold text-slate-600">Repo</th>
                    <th className="px-4 py-3 font-semibold text-slate-600">PR</th>
                    <th className="px-4 py-3 font-semibold text-slate-600">Status</th>
                    <th className="px-4 py-3 font-semibold text-slate-600">Progress</th>
                    <th className="px-4 py-3 font-semibold text-slate-600">Findings</th>
                    <th className="px-4 py-3 font-semibold text-slate-600">Created</th>
                    <th className="px-4 py-3 font-semibold text-slate-600 text-right">Action</th>
                  </tr>
                </thead>
                <tbody>
                  {runs.length === 0 ? (
                    <tr>
                      <td colSpan={8} className="px-4 py-8 text-center text-slate-500">
                        No runs yet. Start an analysis from the home view.
                      </td>
                    </tr>
                  ) : (
                    runs.map((r) => (
                      <tr key={r.run_id} className="border-b hover:bg-slate-50 cursor-pointer group" onClick={() => openRun(r.run_id)}>
                        <td className="px-4 py-3 text-slate-400 truncate max-w-xs">{r.run_id}</td>
                        <td className="px-4 py-3 text-slate-700">{r.repo_name}</td>
                        <td className="px-4 py-3 text-slate-700">{r.pr_number ?? '—'}</td>
                        <td className="px-4 py-3">
                          <span
                            className={`inline-flex px-2 py-0.5 rounded text-xs font-medium ${
                              r.status === 'completed'
                                ? 'bg-green-100 text-green-700'
                                : r.status === 'failed'
                                  ? 'bg-red-100 text-red-700'
                                  : 'bg-yellow-100 text-yellow-700'
                            }`}
                          >
                            {r.status}
                          </span>
                        </td>
                        <td className="px-4 py-3 text-slate-700">{r.progress}%</td>
                        <td className="px-4 py-3 text-slate-700 font-medium">{r.total_findings}</td>
                        <td className="px-4 py-3 text-slate-400 text-xs">{new Date(r.created_at).toLocaleString()}</td>
                        <td className="px-4 py-3 text-right">
                          <span className="text-xs text-slate-400 group-hover:text-green-600 underline underline-offset-4">Open</span>
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </section>
        )}

        {/* ---------- RUN DETAIL ---------- */}
        {view === 'runDetail' && currentRun && (
          <section className="space-y-4">
            <div className="flex items-center justify-between">
              <button
                onClick={() => setView('runs')}
                className="text-xs inline-flex items-center gap-1 text-slate-600 hover:text-slate-900"
              >
                ← Back to runs
              </button>
              <div className="flex gap-2">
                <span className={`text-xs font-semibold px-2 py-1 rounded ${
                  currentRun.status === 'completed' ? 'bg-green-100 text-green-700' :
                  currentRun.status === 'failed' ? 'bg-red-100 text-red-700' :
                  'bg-yellow-100 text-yellow-700'
                }`}>
                  {currentRun.status}
                </span>
                <span className="text-xs text-slate-500">{currentRun.progress}%</span>
              </div>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
              <div className="bg-white p-4 border rounded-lg">
                <div className="text-xs text-slate-500 uppercase tracking-wider">Run ID</div>
                <div className="font-mono text-sm text-slate-700 truncate">{currentRun.run_id}</div>
              </div>
              <div className="bg-white p-4 border rounded-lg">
                <div className="text-xs text-slate-500 uppercase tracking-wider">Repository</div>
                <div className="font-mono text-sm text-slate-700">{currentRun.repo_name}</div>
              </div>
              <div className="bg-white p-4 border rounded-lg">
                <div className="text-xs text-slate-500 uppercase tracking-wider">PR</div>
                <div className="font-mono text-sm text-slate-700">{currentRun.pr_number ?? '—'}</div>
              </div>
              <div className="bg-white p-4 border rounded-lg">
                <div className="text-xs text-slate-500 uppercase tracking-wider">Findings</div>
                <div className="font-mono text-sm text-slate-700 font-bold">{report?.findings.length ?? currentRun.total_findings}</div>
              </div>
            </div>

            {report && (
              <div className="bg-white border rounded-xl shadow-sm overflow-hidden">
                <div className="px-6 py-4 border-b bg-slate-50">
                  <h3 className="text-lg font-bold">Documentation Drift Findings ({report.findings.length})</h3>
                  <p className="text-sm text-slate-500 mt-1">
                    {report.repo_name}{report.pr_number ? ` · PR#${report.pr_number}` : ''} ·
                    {report.total_files_analyzed} files · {report.total_symbols_changed} code changes ·
                    {report.total_doc_sentences_scanned} doc sentences ·
                    {report.execution_time_seconds.toFixed(1)}s
                  </p>
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-sm">
                    <thead className="bg-slate-50">
                      <tr>
                        <th className="px-4 py-3 font-semibold text-slate-600">Type</th>
                        <th className="px-4 py-3 font-semibold text-slate-600">Severity</th>
                        <th className="px-4 py-3 font-semibold text-slate-600">Confidence</th>
                        <th className="px-4 py-3 font-semibold text-slate-600">Doc Location</th>
                        <th className="px-4 py-3 font-semibold text-slate-600">Code Location</th>
                        <th className="px-4 py-3 font-semibold text-slate-600 text-right">Finding ID</th>
                        <th className="px-4 py-3 font-semibold text-slate-600 text-right">Action</th>
                      </tr>
                    </thead>
                    <tbody>
                      {report.findings.length === 0 ? (
                        <tr>
                          <td colSpan={7} className="px-4 py-8 text-center text-slate-500">
                            ✓ No documentation drift detected
                          </td>
                        </tr>
                      ) : (
                        report.findings.map((f) => (
                          <tr key={f.id} className="border-b hover:bg-slate-50 group cursor-pointer" onClick={() => openFinding(currentRun.run_id, f.id)}>
                            <td className="px-4 py-3">
                              <span className={`inline-flex px-2 py-1 rounded text-xs font-semibold ${driftTypeBadge(f.drift_type)}`}>
                                {f.drift_type}
                              </span>
                            </td>
                            <td className="px-4 py-3">
                              <span className={`${severityColor(f.severity)} font-semibold`}>{f.severity}</span>
                            </td>
                            <td className="px-4 py-3 text-slate-700">
                              {(f.confidence * 100).toFixed(0)}%
                            </td>
                            <td className="px-4 py-3 text-slate-700 font-mono text-xs">
                              {f.doc_path}:{f.doc_line_number}
                            </td>
                            <td className="px-4 py-3 text-slate-700 font-mono text-xs">
                              {f.code_file_path}:{f.code_line_start}-{f.code_line_end}
                            </td>
                            <td className="px-4 py-3 text-right text-slate-400 truncate max-w-xs group-hover:text-slate-900 group-hover:no-underline">
                              {f.id}
                            </td>
                            <td className="px-4 py-3 text-right">
                              <span className="text-xs text-green-600 underline underline-offset-4 group-hover:text-green-700">Inspect</span>
                            </td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {!report && currentRun.status !== 'completed' && currentRun.status !== 'failed' && (
              <div className="bg-white p-8 border rounded-xl text-center">
                <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-green-600 mx-auto mb-3"></div>
                <p className="text-slate-500 text-sm">Analysis running…</p>
              </div>
            )}
          </section>
        )}

        {/* ---------- FINDING DETAIL ---------- */}
        {view === 'findingDetail' && currentFinding && currentRun && (
          <section className="space-y-4">
            <div className="flex items-center justify-between">
              <button
                onClick={() => setView('runDetail')}
                className="text-xs inline-flex items-center gap-1 text-slate-600 hover:text-slate-900"
              >
                ← Back to run {currentRun.run_id.slice(0, 8)}
              </button>
              <div className="text-xs text-slate-500">Finding ID: {currentFinding.finding.id}</div>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
              <div className="bg-white border rounded-xl shadow-sm p-6">
                <h3 className="font-bold text-lg mb-2">Finding</h3>
                <div className="space-y-3 text-sm">
                  <div className="flex justify-between border-b pb-2">
                    <span className="text-slate-500">Drift Type</span>
                    <span className={`font-semibold ${driftTypeBadge(currentFinding.finding.drift_type)}`}>
                      {currentFinding.finding.drift_type}
                    </span>
                  </div>
                  <div className="flex justify-between border-b pb-2">
                    <span className="text-slate-500">Severity</span>
                    <span className={`${severityColor(currentFinding.finding.severity)} font-semibold`}>
                      {currentFinding.finding.severity}
                    </span>
                  </div>
                  <div className="flex justify-between border-b pb-2">
                    <span className="text-slate-500">Confidence</span>
                    <span className="font-semibold">{ (currentFinding.finding.confidence * 100).toFixed(0) }%</span>
                  </div>
                  <div className="border-b pb-2">
                    <span className="block text-xs text-slate-500 mb-1">Explanation</span>
                    <p className="text-slate-700">{currentFinding.finding.explanation}</p>
                  </div>
                  <div className="border-b pb-2">
                    <span className="block text-xs text-slate-500 mb-1">Doc</span>
                    <p className="font-mono text-xs text-slate-700">{currentFinding.finding.doc_path}:{currentFinding.finding.doc_line_number}</p>
                  </div>
                  <div className="border-b pb-2">
                    <span className="block text-xs text-slate-500 mb-1">Code</span>
                    <p className="font-mono text-xs text-slate-700">{currentFinding.finding.code_file_path}:{currentFinding.finding.code_line_start}-{currentFinding.finding.code_line_end}</p>
                  </div>
                </div>
              </div>

              <div className="bg-white border rounded-xl shadow-sm p-6">
                <h3 className="font-bold text-lg mb-4">Side-by-Side</h3>
                <div className="grid grid-cols-2 gap-4">
                  <div>
                    <label className="text-xs text-slate-500 mb-1 uppercase">Documentation</label>
                    <div className="bg-red-50 border border-red-100 rounded p-3 font-mono text-xs text-red-800 whitespace-pre-wrap break-words">
                      “{currentFinding.doc_sentence}”
                    </div>
                    <div className="mt-2 text-xs text-slate-500">Line {currentFinding.doc_line_number}</div>
                  </div>
                  <div>
                    <label className="text-xs text-slate-500 mb-1 uppercase">Code Diff</label>
                    <div className="bg-slate-900 border border-slate-700 rounded p-3 font-mono text-xs text-slate-200 whitespace-pre-wrap break-words overflow-y-auto max-h-64">
                      {currentFinding.code_diff_hunk.split('\n').map((line, i) => (
                        <div key={i} className={line.startsWith('+') ? 'text-green-400' : line.startsWith('-') ? 'text-red-400' : 'text-slate-400'}>
                          {line}
                        </div>
                      ))}
                    </div>
                  </div>
                </div>

                <div className="mt-6 pt-6 border-t">
                  <label className="block text-xs text-slate-500 mb-1 uppercase">Suggested Fix</label>
                  <div className="bg-green-50 border border-green-100 rounded p-3 font-mono text-xs text-green-800 whitespace-pre-wrap break-words">
                    {currentFinding.finding.suggested_fix}
                  </div>
                </div>
              </div>
            </div>
          </section>
        )}
      </main>
    </div>
  );
}
