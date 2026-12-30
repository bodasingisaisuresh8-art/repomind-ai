import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.cache import TTLCache
from app.config import get_settings
from app.github_client import (
    GitHubClient,
    GitHubClientError,
    GitHubRateLimitError,
    parse_github_url,
)
from app.graph import build_analysis_graph
from app.llm_client import GeminiClientError, GeminiJSONClient, GeminiRateLimitError
from app.schemas import (
    AnalyzeRequest,
    DeleteAnalysisResponse,
    HealthResponse,
    RepoAnalysisReport,
    RepoPreviewRequest,
    RepoSnapshot,
    SavedAnalysisListResponse,
)
from app.storage import MongoAnalysisStore, StorageUnavailableError

logger = logging.getLogger(__name__)

settings = get_settings()
cache = TTLCache(ttl_seconds=settings.cache_ttl_seconds, max_size=64)
github_client = GitHubClient(settings)
llm_client = GeminiJSONClient(settings)
storage = MongoAnalysisStore(settings)
analysis_graph = build_analysis_graph(settings, github_client, llm_client, cache)


@asynccontextmanager
async def lifespan(_: FastAPI):
    status = await storage.ping()
    if status["connected"]:
        logger.info(
            "Connected to local MongoDB '%s' (%s saved analyses).",
            settings.mongodb_db_name,
            status["count"],
        )
    else:
        logger.warning(
            "MongoDB is not reachable at startup; continuing without persistence. (%s)",
            status["error"],
        )
    try:
        yield
    finally:
        storage.close()


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
    description=(
        "Phase 3 Backend: Safely fetches small public Python/JavaScript GitHub repos, "
        "runs a rate-limit-friendly LangGraph + Gemini free-tier analysis pipeline, and "
        "persists results in local MongoDB keyed by repo and commit SHA. "
        "Never executes repo code and keeps working if MongoDB is stopped."
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(GitHubRateLimitError)
async def github_rate_limit_handler(_, exc: GitHubRateLimitError) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"detail": exc.message, "reset_at": exc.reset_at},
    )


@app.exception_handler(GitHubClientError)
async def github_client_error_handler(_, exc: GitHubClientError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


@app.exception_handler(GeminiRateLimitError)
async def gemini_rate_limit_handler(_, exc: GeminiRateLimitError) -> JSONResponse:
    return JSONResponse(status_code=429, content={"detail": exc.message})


@app.exception_handler(GeminiClientError)
async def gemini_client_error_handler(_, exc: GeminiClientError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


@app.exception_handler(StorageUnavailableError)
async def storage_unavailable_handler(_, exc: StorageUnavailableError) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": exc.message})


def _snapshot_cache_key(owner: str, repo: str, ref: str | None) -> str:
    return f"snapshot:{owner.lower()}/{repo.lower()}@{(ref or 'DEFAULT').lower()}"


def _report_commit_cache_key(repo_full_name: str, commit_sha: str) -> str:
    return f"report:{repo_full_name.strip().lower()}@{commit_sha.strip().lower()}"


def _strip_content_if_needed(snapshot: RepoSnapshot, include_content: bool) -> RepoSnapshot:
    if include_content:
        return snapshot
    return snapshot.model_copy(
        update={
            "files": [f.model_copy(update={"content": None}) for f in snapshot.files]
        }
    )


@app.get("/health", response_model=HealthResponse, tags=["System"])
async def health_check() -> HealthResponse:
    stats = cache.stats()
    db_status = await storage.ping()
    return HealthResponse(
        status="ok",
        app=settings.app_name,
        version=settings.app_version,
        gemini_model=settings.gemini_model,
        gemini_key_configured=settings.has_gemini_key,
        github_token_configured=settings.has_github_token,
        cache_entries=stats["entries"],
        cache_hits=stats["hits"],
        cache_misses=stats["misses"],
        mongodb_connected=bool(db_status["connected"]),
        mongodb_db_name=settings.mongodb_db_name,
        saved_analyses_count=db_status["count"],
    )


@app.post("/api/v1/repo/preview", response_model=RepoSnapshot, tags=["Repository"])
async def preview_repository(payload: RepoPreviewRequest) -> RepoSnapshot:
    """Validate a GitHub repo URL, fetch & filter key files safely, and cache the snapshot."""
    parsed = parse_github_url(payload.repo_url)
    cache_key = _snapshot_cache_key(parsed.owner, parsed.repo, parsed.branch)

    if not payload.force_refresh:
        cached = cache.get(cache_key)
        if cached is not None:
            result = cached.model_copy(update={"cache_hit": True})
            return _strip_content_if_needed(result, payload.include_content)

    snapshot = await github_client.fetch_repo_snapshot(payload.repo_url)
    cache.set(cache_key, snapshot)
    if parsed.branch is None:
        resolved_key = _snapshot_cache_key(
            snapshot.metadata.owner,
            snapshot.metadata.name,
            snapshot.metadata.requested_branch,
        )
        cache.set(resolved_key, snapshot)

    return _strip_content_if_needed(snapshot, payload.include_content)


@app.post("/api/v1/analyze", response_model=RepoAnalysisReport, tags=["Analysis"])
async def analyze_repository(payload: AnalyzeRequest) -> RepoAnalysisReport:
    """Run (or reuse from MongoDB/cache) the LangGraph + Gemini analysis for repo + commit."""
    # Validate URL and resolve canonical repo metadata + exact HEAD commit SHA
    parse_github_url(payload.repo_url)
    metadata, commit_sha, initial_rate_limit = await github_client.resolve_repo_head(
        payload.repo_url
    )

    if not payload.force_refresh and commit_sha:
        commit_key = _report_commit_cache_key(metadata.full_name, commit_sha)

        # 1) Prefer persistent MongoDB cache (survives server restarts, avoids Gemini calls)
        saved = await storage.get_by_repo_commit(metadata.full_name, commit_sha)
        if saved is not None:
            cache.set(commit_key, saved)
            return saved.model_copy(
                update={
                    "cache_hit": True,
                    "served_from": "mongodb",
                    "saved_to_db": True,
                    "rate_limit": initial_rate_limit,
                }
            )

        # 2) Fall back to in-memory cache (keeps repeat calls free even when MongoDB is stopped)
        cached = cache.get(commit_key)
        if cached is not None:
            return cached.model_copy(
                update={
                    "cache_hit": True,
                    "served_from": "memory",
                    "rate_limit": initial_rate_limit,
                }
            )

    # Fail fast before fetching full file contents if Gemini key is not configured
    if not settings.has_gemini_key:
        raise GeminiClientError(
            "GEMINI_API_KEY is missing or still set to the placeholder in .env. "
            "Add your free Gemini API key, save .env, and restart the server.",
            status_code=503,
        )

    final_state = await analysis_graph.ainvoke(
        {
            "repo_url": payload.repo_url,
            "force_refresh": payload.force_refresh,
            "preloaded_metadata": metadata,
            "commit_sha": commit_sha,
            "initial_rate_limit": initial_rate_limit,
        }
    )
    report: RepoAnalysisReport = final_state["report"]

    # Persist to local MongoDB keyed by (repo_key, commit_sha); non-fatal if MongoDB is stopped
    report = await storage.save_report(report)

    resolved_commit = report.commit_sha or commit_sha
    if resolved_commit:
        cache.set(
            _report_commit_cache_key(report.metadata.full_name, resolved_commit),
            report,
        )

    return report


@app.get("/api/v1/analyses", response_model=SavedAnalysisListResponse, tags=["Saved Analyses"])
async def list_saved_analyses(
    repo: Optional[str] = Query(
        default=None,
        description="Optional case-insensitive filter on owner/repo.",
    ),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> SavedAnalysisListResponse:
    """List saved repository analyses from local MongoDB (newest first)."""
    return await storage.list_analyses(repo=repo, limit=limit, offset=offset)


@app.get("/api/v1/analyses/{analysis_id}", response_model=RepoAnalysisReport, tags=["Saved Analyses"])
async def get_saved_analysis(analysis_id: str) -> RepoAnalysisReport:
    """Retrieve a single saved analysis report by its MongoDB ID."""
    report = await storage.get_by_id(analysis_id)
    if report is None:
        raise HTTPException(
            status_code=404,
            detail=f"Saved analysis '{analysis_id}' was not found.",
        )
    return report


@app.delete("/api/v1/analyses/{analysis_id}", response_model=DeleteAnalysisResponse, tags=["Saved Analyses"])
async def delete_saved_analysis(analysis_id: str) -> DeleteAnalysisResponse:
    """Delete a saved analysis report from MongoDB and evict it from the in-memory cache."""
    deleted = await storage.delete_by_id(analysis_id)
    if deleted is None:
        raise HTTPException(
            status_code=404,
            detail=f"Saved analysis '{analysis_id}' was not found.",
        )

    if deleted.get("repo_key") and deleted.get("commit_sha"):
        cache.delete(
            _report_commit_cache_key(deleted["repo_key"], deleted["commit_sha"])
        )

    return DeleteAnalysisResponse(
        deleted=True,
        id=deleted["id"],
        repo_full_name=deleted.get("repo_full_name") or None,
        commit_sha=deleted.get("commit_sha") or None,
    )


@app.delete("/api/v1/cache", tags=["System"])
async def clear_cache() -> dict[str, str]:
    """Clear only the in-memory cache (saved MongoDB analyses are preserved)."""
    cache.clear()
    return {"status": "cleared"}


@app.get("/", tags=["System"])
async def root() -> dict[str, str]:
    return {
        "name": settings.app_name,
        "phase": "3 - Local MongoDB Persistence (Gemini Free Tier)",
        "docs": "/docs",
        "health": "/health",
        "analyses": "/api/v1/analyses",
    }
