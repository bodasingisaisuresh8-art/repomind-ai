import {
  AlertTriangle,
  Database,
  Eye,
  GitCommitHorizontal,
  Loader2,
  RefreshCw,
  Search,
  Trash2,
} from "lucide-react";

function shortSha(sha) {
  return sha ? sha.slice(0, 7) : "unknown";
}

function formatDate(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export default function SavedAnalyses({
  items,
  total,
  loading,
  error,
  filter,
  onFilterChange,
  onRefresh,
  onView,
  onDelete,
  activeId,
  viewingId,
  deletingId,
}) {
  return (
    <aside className="saved-panel">
      <div className="saved-header">
        <div className="saved-title-row">
          <Database size={16} />
          <h2>Saved Analyses</h2>
          {typeof total === "number" && !error && (
            <span className="count-pill">{total}</span>
          )}
        </div>
        <button
          type="button"
          className="icon-btn"
          onClick={onRefresh}
          disabled={loading}
          title="Refresh saved analyses"
          aria-label="Refresh saved analyses"
        >
          <RefreshCw size={15} className={loading ? "spin" : ""} />
        </button>
      </div>

      <div className="saved-search">
        <Search size={14} className="saved-search-icon" />
        <input
          type="text"
          value={filter}
          onChange={(e) => onFilterChange(e.target.value)}
          placeholder="Filter by owner/repo…"
          aria-label="Filter saved analyses"
        />
      </div>

      {error ? (
        <div className="saved-notice warning">
          <AlertTriangle size={15} />
          <div>
            <strong>Saved history unavailable</strong>
            <p>{error}</p>
          </div>
        </div>
      ) : loading && items.length === 0 ? (
        <div className="saved-empty">
          <Loader2 size={18} className="spin" />
          <span>Loading saved analyses…</span>
        </div>
      ) : items.length === 0 ? (
        <div className="saved-empty">
          <p>
            {filter.trim()
              ? "No saved analyses match that filter."
              : "No saved analyses yet. Analyze a GitHub repository to save it here."}
          </p>
        </div>
      ) : (
        <ul className="saved-list">
          {items.map((item) => {
            const isActive = activeId && activeId === item.id;
            const isViewing = viewingId === item.id;
            const isDeleting = deletingId === item.id;
            const counts = item.counts || {};

            return (
              <li
                key={item.id}
                className={`saved-card ${isActive ? "active" : ""}`}
              >
                <div className="saved-card-top">
                  <div className="saved-repo" title={item.repo_full_name}>
                    {item.repo_full_name}
                  </div>
                  <span className="style-tag">
                    {item.architecture_style || "App"}
                  </span>
                </div>

                <div className="saved-meta">
                  <span className="meta-chip" title={item.commit_sha}>
                    <GitCommitHorizontal size={12} />
                    {shortSha(item.commit_sha)}
                  </span>
                  {item.branch && (
                    <span className="meta-text">{item.branch}</span>
                  )}
                  <span className="meta-text">
                    {formatDate(item.analyzed_at)}
                  </span>
                </div>

                <div className="saved-counts">
                  <span>{counts.dependencies ?? 0} deps</span>
                  <span>{counts.api_endpoints ?? 0} APIs</span>
                  <span>{counts.likely_bugs ?? 0} bugs</span>
                </div>

                <div className="saved-card-actions">
                  <button
                    type="button"
                    className="btn-secondary btn-sm"
                    onClick={() => onView(item.id)}
                    disabled={isViewing || isDeleting}
                  >
                    {isViewing ? (
                      <Loader2 size={13} className="spin" />
                    ) : (
                      <Eye size={13} />
                    )}
                    <span>{isActive ? "Viewing" : "View"}</span>
                  </button>
                  <button
                    type="button"
                    className="btn-danger btn-sm"
                    onClick={() => onDelete(item)}
                    disabled={isDeleting || isViewing}
                  >
                    {isDeleting ? (
                      <Loader2 size={13} className="spin" />
                    ) : (
                      <Trash2 size={13} />
                    )}
                    <span>Delete</span>
                  </button>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </aside>
  );
}
