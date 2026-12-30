import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  BookOpen,
  Bug,
  CheckCircle2,
  Database,
  ExternalLink,
  GitBranch,
  GitCommitHorizontal,
  Lightbulb,
  Loader2,
  Network,
  Package,
  Plug,
  Sparkles,
  Star,
} from "lucide-react";
import {
  analyzeRepo,
  deleteSavedAnalysis,
  fetchHealth,
  getSavedAnalysis,
  listSavedAnalyses,
} from "./api.js";
import MermaidDiagram from "./components/MermaidDiagram.jsx";
import SavedAnalyses from "./components/SavedAnalyses.jsx";

const EXAMPLE_REPOS = [
  "https://github.com/pallets/click",
  "https://github.com/psf/requests-html",
  "https://github.com/sindresorhus/is",
];

const TABS = [
  { id: "architecture", label: "Architecture", icon: Network },
  { id: "dependencies", label: "Dependencies", icon: Package },
  { id: "endpoints", label: "API Endpoints", icon: Plug },
  { id: "bugs", label: "Bugs", icon: Bug },
  { id: "documentation", label: "Documentation", icon: BookOpen },
  { id: "suggestions", label: "Suggestions", icon: Lightbulb },
];

function shortSha(sha) {
  return sha ? sha.slice(0, 7) : "";
}

function sourceLabel(report) {
  if (!report) return "";
  if (report.served_from === "mongodb") return "Loaded from MongoDB (saved)";
  if (report.served_from === "memory") return "Served from memory cache";
  return report.saved_to_db
    ? "Fresh Gemini analysis · Saved"
    : "Fresh Gemini analysis · Not saved";
}

function formatDate(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString();
}

export default function App() {
  const [health, setHealth] = useState(null);
  const [healthError, setHealthError] = useState("");

  const [repoUrl, setRepoUrl] = useState("");
  const [forceRefresh, setForceRefresh] = useState(false);
  const [analyzing, setAnalyzing] = useState(false);
  const [error, setError] = useState("");

  const [report, setReport] = useState(null);
  const [activeTab, setActiveTab] = useState("architecture");

  const [savedItems, setSavedItems] = useState([]);
  const [savedTotal, setSavedTotal] = useState(0);
  const [savedLoading, setSavedLoading] = useState(false);
  const [savedError, setSavedError] = useState("");
  const [savedFilter, setSavedFilter] = useState("");
  const [viewingId, setViewingId] = useState(null);
  const [deletingId, setDeletingId] = useState(null);

  const loadHealth = useCallback(async () => {
    try {
      const data = await fetchHealth();
      setHealth(data);
      setHealthError("");
    } catch (err) {
      setHealth(null);
      setHealthError(err.message || "Backend unreachable.");
    }
  }, []);

  const loadSavedList = useCallback(async (repoQuery = "") => {
    setSavedLoading(true);
    try {
      const data = await listSavedAnalyses({ repo: repoQuery, limit: 50 });
      setSavedItems(data.items || []);
      setSavedTotal(data.total ?? 0);
      setSavedError("");
    } catch (err) {
      setSavedItems([]);
      setSavedTotal(0);
      setSavedError(
        err.message ||
          "MongoDB is unavailable. Start MongoDB to browse saved analyses."
      );
    } finally {
      setSavedLoading(false);
    }
  }, []);

  useEffect(() => {
    loadHealth();
  }, [loadHealth]);

  useEffect(() => {
    const timer = setTimeout(() => {
      loadSavedList(savedFilter);
    }, 180);
    return () => clearTimeout(timer);
  }, [savedFilter, loadSavedList]);

  async function handleAnalyze(event) {
    event.preventDefault();
    const trimmed = repoUrl.trim();
    if (!trimmed) {
      setError("Please enter a public GitHub repository URL.");
      return;
    }

    setError("");
    setAnalyzing(true);
    try {
      const result = await analyzeRepo(trimmed, forceRefresh);
      setReport(result);
      setActiveTab("architecture");
      // Refresh status & saved history right after analysis completes
      loadHealth();
      loadSavedList(savedFilter);
    } catch (err) {
      setError(err.message || "Analysis failed.");
    } finally {
      setAnalyzing(false);
    }
  }

  async function handleViewSaved(analysisId) {
    setError("");
    setViewingId(analysisId);
    try {
      const data = await getSavedAnalysis(analysisId);
      setReport(data);
      setRepoUrl(data.metadata?.url || "");
      setActiveTab("architecture");
    } catch (err) {
      setError(err.message || "Could not load the saved analysis.");
    } finally {
      setViewingId(null);
    }
  }

  async function handleDeleteSaved(item) {
    const confirmed = window.confirm(
      `Delete saved analysis for ${item.repo_full_name} (${shortSha(
        item.commit_sha
      )})?`
    );
    if (!confirmed) return;

    setError("");
    setDeletingId(item.id);
    try {
      await deleteSavedAnalysis(item.id);
      if (report?.analysis_id === item.id) {
        setReport(null);
      }
      await Promise.all([loadSavedList(savedFilter), loadHealth()]);
    } catch (err) {
      setError(err.message || "Could not delete the saved analysis.");
    } finally {
      setDeletingId(null);
    }
  }

  const tabCounts = useMemo(() => {
    if (!report) return {};
    return {
      architecture: report.architecture?.components?.length || 0,
      dependencies: report.dependencies?.length || 0,
      endpoints: report.api_endpoints?.length || 0,
      bugs: report.likely_bugs?.length || 0,
      documentation: report.documentation?.key_modules?.length || 0,
      suggestions: report.improvements?.length || 0,
    };
  }, [report]);

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <div className="brand-icon">
            <Sparkles size={18} />
          </div>
          <div>
            <h1>RepoMind AI</h1>
            <p className="brand-sub">GitHub repository analyzer</p>
          </div>
        </div>

        <div className="status-group">
          {health ? (
            <>
              <span className="status-pill ok">
                <CheckCircle2 size={13} />
                Backend OK
              </span>
              <span
                className={`status-pill ${
                  health.mongodb_connected ? "ok" : "warn"
                }`}
              >
                <Database size={13} />
                {health.mongodb_connected
                  ? `MongoDB (${health.saved_analyses_count ?? 0})`
                  : "MongoDB offline"}
              </span>
              {health.gemini_model && (
                <span className="status-pill neutral">{health.gemini_model}</span>
              )}
            </>
          ) : (
            <span className="status-pill bad" title={healthError}>
              <AlertCircle size={13} />
              Backend offline
            </span>
          )}
        </div>
      </header>

      <div className="workspace">
        <main className="main-panel">
          <section className="analyze-card">
            <form onSubmit={handleAnalyze} className="analyze-form">
              <label htmlFor="repo-url" className="field-label">
                Public GitHub Repository URL
              </label>
              <div className="input-row">
                <input
                  id="repo-url"
                  type="url"
                  value={repoUrl}
                  onChange={(e) => setRepoUrl(e.target.value)}
                  placeholder="https://github.com/owner/repository"
                  disabled={analyzing}
                  autoComplete="off"
                />
                <button
                  type="submit"
                  className="btn-primary"
                  disabled={analyzing || !repoUrl.trim()}
                >
                  {analyzing ? (
                    <>
                      <Loader2 size={16} className="spin" />
                      Analyzing…
                    </>
                  ) : (
                    <>
                      <Sparkles size={16} />
                      Analyze
                    </>
                  )}
                </button>
              </div>

              <div className="form-footer">
                <div className="example-row">
                  <span className="example-label">Try:</span>
                  {EXAMPLE_REPOS.map((url) => (
                    <button
                      key={url}
                      type="button"
                      className="example-chip"
                      onClick={() => setRepoUrl(url)}
                      disabled={analyzing}
                    >
                      {url.replace("https://github.com/", "")}
                    </button>
                  ))}
                </div>

                <label className="checkbox-label">
                  <input
                    type="checkbox"
                    checked={forceRefresh}
                    onChange={(e) => setForceRefresh(e.target.checked)}
                    disabled={analyzing}
                  />
                  <span>Force refresh (bypass saved cache)</span>
                </label>
              </div>
            </form>
          </section>

          {error && (
            <div className="alert-banner error" role="alert">
              <AlertCircle size={18} />
              <div>
                <strong>Error</strong>
                <p>{error}</p>
              </div>
            </div>
          )}

          {analyzing && (
            <div className="loading-card">
              <Loader2 size={24} className="spin" />
              <div>
                <strong>Analyzing repository…</strong>
                <p>
                  Checking MongoDB cache by commit SHA. If not cached yet, the
                  backend fetches key files and runs Gemini analysis (usually
                  15–35 seconds).
                </p>
              </div>
            </div>
          )}

          {!analyzing && !report && (
            <section className="empty-state">
              <Network size={36} className="empty-icon" />
              <h2>Ready to analyze a repository</h2>
              <p>
                Paste a public GitHub URL above and click{" "}
                <strong>Analyze</strong>, or open a previous report from{" "}
                <strong>Saved Analyses</strong>.
              </p>
            </section>
          )}

          {!analyzing && report && (
            <section className="report-card">
              <div className="report-header">
                <div>
                  <div className="report-title-row">
                    <h2>{report.metadata?.full_name}</h2>
                    {report.metadata?.url && (
                      <a
                        href={report.metadata.url}
                        target="_blank"
                        rel="noreferrer"
                        className="repo-link"
                        title="Open repository on GitHub"
                      >
                        <ExternalLink size={15} />
                      </a>
                    )}
                  </div>
                  {report.metadata?.description && (
                    <p className="report-desc">{report.metadata.description}</p>
                  )}
                  <div className="report-meta-row">
                    <span
                      className={`source-badge ${
                        report.served_from === "mongodb"
                          ? "mongo"
                          : report.served_from === "memory"
                          ? "mem"
                          : "fresh"
                      }`}
                    >
                      {sourceLabel(report)}
                    </span>
                    {report.commit_sha && (
                      <span className="meta-chip" title={report.commit_sha}>
                        <GitCommitHorizontal size={13} />
                        {shortSha(report.commit_sha)}
                      </span>
                    )}
                    {report.metadata?.requested_branch && (
                      <span className="meta-chip">
                        <GitBranch size={13} />
                        {report.metadata.requested_branch}
                      </span>
                    )}
                    <span className="meta-chip">
                      <Star size={13} />
                      {report.metadata?.stars ?? 0}
                    </span>
                    <span className="meta-text">
                      {formatDate(report.analyzed_at)}
                    </span>
                  </div>
                </div>

                <div className="stats-mini">
                  <div>
                    <strong>{report.stats?.fetched_files ?? 0}</strong>
                    <span>files</span>
                  </div>
                  <div>
                    <strong>{report.usage?.model || "gemini"}</strong>
                    <span>model</span>
                  </div>
                </div>
              </div>

              {report.usage?.warnings?.length > 0 && (
                <div className="alert-banner warn">
                  <AlertTriangle size={17} />
                  <div>
                    <strong>Notes</strong>
                    <ul>
                      {report.usage.warnings.map((w, idx) => (
                        <li key={idx}>{w}</li>
                      ))}
                    </ul>
                  </div>
                </div>
              )}

              <nav className="tabs-bar" aria-label="Analysis sections">
                {TABS.map(({ id, label, icon: Icon }) => {
                  const count = tabCounts[id];
                  return (
                    <button
                      key={id}
                      type="button"
                      className={`tab-btn ${activeTab === id ? "active" : ""}`}
                      onClick={() => setActiveTab(id)}
                    >
                      <Icon size={15} />
                      <span>{label}</span>
                      {typeof count === "number" && (
                        <span className="tab-count">{count}</span>
                      )}
                    </button>
                  );
                })}
              </nav>

              <div className="tab-panel">
                {activeTab === "architecture" && (
                  <ArchitectureTab architecture={report.architecture} />
                )}
                {activeTab === "dependencies" && (
                  <DependenciesTab dependencies={report.dependencies} />
                )}
                {activeTab === "endpoints" && (
                  <EndpointsTab endpoints={report.api_endpoints} />
                )}
                {activeTab === "bugs" && <BugsTab bugs={report.likely_bugs} />}
                {activeTab === "documentation" && (
                  <DocumentationTab documentation={report.documentation} />
                )}
                {activeTab === "suggestions" && (
                  <SuggestionsTab improvements={report.improvements} />
                )}
              </div>
            </section>
          )}
        </main>

        <SavedAnalyses
          items={savedItems}
          total={savedTotal}
          loading={savedLoading}
          error={savedError}
          filter={savedFilter}
          onFilterChange={setSavedFilter}
          onRefresh={() => {
            loadSavedList(savedFilter);
            loadHealth();
          }}
          onView={handleViewSaved}
          onDelete={handleDeleteSaved}
          activeId={report?.analysis_id || null}
          viewingId={viewingId}
          deletingId={deletingId}
        />
      </div>
    </div>
  );
}

function ArchitectureTab({ architecture }) {
  if (!architecture) {
    return <p className="muted">No architecture details available.</p>;
  }
  return (
    <div className="tab-stack">
      <div className="section-box">
        <div className="section-box-header">
          <h3>Overview</h3>
          <span className="style-tag">{architecture.style || "Unknown"}</span>
        </div>
        <p className="prose">{architecture.summary}</p>
      </div>

      <MermaidDiagram chart={architecture.mermaid_diagram} />

      {architecture.components?.length > 0 && (
        <div className="section-box">
          <h3>Components</h3>
          <div className="card-grid">
            {architecture.components.map((comp, idx) => (
              <div key={`${comp.name}-${idx}`} className="item-card">
                <h4>{comp.name}</h4>
                <p>{comp.role}</p>
                {comp.files?.length > 0 && (
                  <div className="tag-list">
                    {comp.files.map((f) => (
                      <code key={f} className="file-chip">
                        {f}
                      </code>
                    ))}
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {architecture.data_flow?.length > 0 && (
        <div className="section-box">
          <h3>Data Flow</h3>
          <ol className="step-list">
            {architecture.data_flow.map((step, idx) => (
              <li key={idx}>{step}</li>
            ))}
          </ol>
        </div>
      )}
    </div>
  );
}

function DependenciesTab({ dependencies }) {
  if (!dependencies?.length) {
    return <p className="muted">No dependencies were detected in this repo.</p>;
  }
  return (
    <div className="table-wrap">
      <table className="data-table">
        <thead>
          <tr>
            <th>Package</th>
            <th>Version</th>
            <th>Ecosystem</th>
            <th>Kind</th>
            <th>Purpose</th>
            <th>Source</th>
          </tr>
        </thead>
        <tbody>
          {dependencies.map((dep, idx) => (
            <tr key={`${dep.name}-${idx}`}>
              <td>
                <code className="pkg-name">{dep.name}</code>
              </td>
              <td>{dep.version || "—"}</td>
              <td>
                <span className="mini-badge neutral">{dep.ecosystem}</span>
              </td>
              <td>
                <span className="mini-badge neutral">{dep.kind}</span>
              </td>
              <td>{dep.purpose || "—"}</td>
              <td>
                {dep.source_file ? (
                  <code className="file-chip">{dep.source_file}</code>
                ) : (
                  "—"
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function EndpointsTab({ endpoints }) {
  if (!endpoints?.length) {
    return (
      <p className="muted">
        No HTTP API endpoints were detected (this may be a library or CLI tool).
      </p>
    );
  }
  return (
    <div className="tab-stack">
      {endpoints.map((ep, idx) => {
        const method = (ep.method || "ANY").toUpperCase();
        return (
          <div key={`${method}-${ep.path}-${idx}`} className="endpoint-row">
            <span className={`method-badge method-${method.toLowerCase()}`}>
              {method}
            </span>
            <div className="endpoint-body">
              <div className="endpoint-top">
                <code className="endpoint-path">{ep.path}</code>
                {ep.framework && (
                  <span className="mini-badge neutral">{ep.framework}</span>
                )}
              </div>
              {ep.summary && <p className="endpoint-summary">{ep.summary}</p>}
              <div className="endpoint-meta">
                {ep.handler && (
                  <span>
                    Handler: <code>{ep.handler}</code>
                  </span>
                )}
                {ep.file && (
                  <span>
                    File: <code className="file-chip">{ep.file}</code>
                  </span>
                )}
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}

function BugsTab({ bugs }) {
  if (!bugs?.length) {
    return <p className="muted">No likely bugs were flagged in the analyzed files.</p>;
  }
  return (
    <div className="tab-stack">
      {bugs.map((bug, idx) => {
        const sev = (bug.severity || "medium").toLowerCase();
        return (
          <div key={`${bug.title}-${idx}`} className="finding-card">
            <div className="finding-header">
              <h4>{bug.title}</h4>
              <span className={`severity-badge sev-${sev}`}>{sev}</span>
            </div>
            {(bug.file || bug.line_hint) && (
              <div className="finding-loc">
                {bug.file && <code className="file-chip">{bug.file}</code>}
                {bug.line_hint && (
                  <span className="meta-text">Line: {bug.line_hint}</span>
                )}
              </div>
            )}
            <p className="prose">{bug.description}</p>
            <div className="fix-box">
              <strong>Suggested fix:</strong> {bug.fix_suggestion}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function DocumentationTab({ documentation }) {
  if (!documentation) {
    return <p className="muted">No documentation summary available.</p>;
  }
  return (
    <div className="tab-stack">
      <div className="section-box">
        <h3>Overview</h3>
        <p className="prose">{documentation.overview}</p>
      </div>

      {documentation.setup_steps?.length > 0 && (
        <div className="section-box">
          <h3>Setup Steps</h3>
          <ol className="step-list">
            {documentation.setup_steps.map((step, idx) => (
              <li key={idx}>
                <span>{step}</span>
              </li>
            ))}
          </ol>
        </div>
      )}

      {documentation.key_modules?.length > 0 && (
        <div className="section-box">
          <h3>Key Modules</h3>
          <div className="module-list">
            {documentation.key_modules.map((mod, idx) => (
              <div key={`${mod.path}-${idx}`} className="module-row">
                <code className="file-chip">{mod.path}</code>
                <span>{mod.role}</span>
              </div>
            ))}
          </div>
        </div>
      )}

      {documentation.usage_notes && (
        <div className="section-box">
          <h3>Usage Notes</h3>
          <p className="prose">{documentation.usage_notes}</p>
        </div>
      )}
    </div>
  );
}

function SuggestionsTab({ improvements }) {
  if (!improvements?.length) {
    return <p className="muted">No improvement suggestions returned.</p>;
  }
  return (
    <div className="tab-stack">
      {improvements.map((item, idx) => {
        const prio = (item.priority || "medium").toLowerCase();
        return (
          <div key={`${item.title}-${idx}`} className="finding-card">
            <div className="finding-header">
              <h4>{item.title}</h4>
              <div className="badge-pair">
                <span className="mini-badge neutral">{item.category}</span>
                <span className={`severity-badge sev-${prio}`}>{prio}</span>
              </div>
            </div>
            <p className="prose">{item.description}</p>
            <div className="fix-box benefit">
              <strong>Benefit:</strong> {item.benefit}
            </div>
          </div>
        );
      })}
    </div>
  );
}
