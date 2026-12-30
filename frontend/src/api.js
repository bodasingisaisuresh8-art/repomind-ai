// All API requests go to the FastAPI backend.
// No API keys (Gemini or GitHub) ever exist in the frontend.

const RAW_BASE = (import.meta.env.VITE_API_BASE_URL || "").trim().replace(/\/+$/, "");

function buildUrl(path) {
  return `${RAW_BASE}${path}`;
}

export class ApiError extends Error {
  constructor(message, status = 0) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function requestJson(path, options = {}) {
  let response;
  try {
    response = await fetch(buildUrl(path), {
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
      ...options,
    });
  } catch {
    throw new ApiError(
      "Could not reach the backend server. Make sure FastAPI is running on http://127.0.0.1:8000.",
      0
    );
  }

  let data = null;
  const contentType = response.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    try {
      data = await response.json();
    } catch {
      data = null;
    }
  }

  if (!response.ok) {
    const detail =
      (data && (data.detail || data.message)) ||
      `Request failed with status ${response.status}.`;
    throw new ApiError(detail, response.status);
  }

  return data;
}

export function fetchHealth() {
  return requestJson("/health", { method: "GET" });
}

export function analyzeRepo(repoUrl, forceRefresh = false) {
  return requestJson("/api/v1/analyze", {
    method: "POST",
    body: JSON.stringify({
      repo_url: repoUrl.trim(),
      force_refresh: Boolean(forceRefresh),
    }),
  });
}

export function listSavedAnalyses({ repo = "", limit = 50, offset = 0 } = {}) {
  const params = new URLSearchParams();
  params.set("limit", String(limit));
  params.set("offset", String(offset));
  if (repo && repo.trim()) {
    params.set("repo", repo.trim());
  }
  return requestJson(`/api/v1/analyses?${params.toString()}`, { method: "GET" });
}

export function getSavedAnalysis(analysisId) {
  return requestJson(`/api/v1/analyses/${encodeURIComponent(analysisId)}`, {
    method: "GET",
  });
}

export function deleteSavedAnalysis(analysisId) {
  return requestJson(`/api/v1/analyses/${encodeURIComponent(analysisId)}`, {
    method: "DELETE",
  });
}
