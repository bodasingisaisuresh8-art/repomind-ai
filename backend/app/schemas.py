from typing import Optional

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: str = "ok"
    app: str
    version: str
    gemini_model: str
    gemini_key_configured: bool
    github_token_configured: bool
    cache_entries: int
    cache_hits: int
    cache_misses: int
    mongodb_connected: bool = False
    mongodb_db_name: str = ""
    saved_analyses_count: Optional[int] = None


class RepoPreviewRequest(BaseModel):
    repo_url: str = Field(
        ...,
        description="Public GitHub repository URL, e.g. https://github.com/tiangolo/fastapi",
        examples=["https://github.com/pallets/flask"],
    )
    include_content: bool = Field(
        default=False,
        description="When true, includes downloaded file text in the response (truncated if large).",
    )
    force_refresh: bool = Field(
        default=False,
        description="When true, bypasses the in-memory cache and refetches from GitHub.",
    )


class RepoFile(BaseModel):
    path: str
    size: int
    category: str  # "manifest" | "doc" | "source" | "test" | "config"
    language: str
    content: Optional[str] = None
    truncated: bool = False


class RepoMetadata(BaseModel):
    owner: str
    name: str
    full_name: str
    url: str
    description: Optional[str] = None
    default_branch: str
    requested_branch: str
    commit_sha: Optional[str] = None
    primary_language: Optional[str] = None
    stars: int = 0
    forks: int = 0
    size_kb: int = 0
    pushed_at: Optional[str] = None
    topics: list[str] = Field(default_factory=list)


class RepoFilterStats(BaseModel):
    total_tree_entries: int
    total_blobs: int
    selected_files: int
    fetched_files: int
    skipped_files: int
    skipped_reasons: dict[str, int] = Field(default_factory=dict)
    total_chars_fetched: int
    tree_truncated: bool = False


class RateLimitInfo(BaseModel):
    remaining: Optional[int] = None
    limit: Optional[int] = None
    reset_at: Optional[str] = None


class RepoSnapshot(BaseModel):
    cache_hit: bool = False
    metadata: RepoMetadata
    stats: RepoFilterStats
    languages: dict[str, int] = Field(default_factory=dict)
    file_tree: list[str] = Field(default_factory=list)
    files: list[RepoFile] = Field(default_factory=list)
    rate_limit: RateLimitInfo = Field(default_factory=RateLimitInfo)


# --- Phase 2: LangGraph Analysis Schemas ---


class AnalyzeRequest(BaseModel):
    repo_url: str = Field(
        ...,
        description="Public GitHub repository URL to analyze.",
        examples=["https://github.com/psf/requests-html"],
    )
    force_refresh: bool = Field(
        default=False,
        description="When true, bypasses the cache and reruns GitHub + Gemini analysis.",
    )


class DependencyItem(BaseModel):
    name: str
    version: Optional[str] = None
    ecosystem: str = "unknown"  # "python" | "javascript" | "unknown"
    kind: str = "runtime"  # "runtime" | "dev" | "peer" | "optional"
    source_file: Optional[str] = None
    purpose: Optional[str] = None


class ApiEndpointItem(BaseModel):
    method: str = "ANY"
    path: str
    handler: Optional[str] = None
    file: Optional[str] = None
    framework: Optional[str] = None
    summary: Optional[str] = None


class BugFinding(BaseModel):
    title: str
    severity: str = "medium"  # "high" | "medium" | "low"
    file: Optional[str] = None
    line_hint: Optional[str] = None
    description: str
    fix_suggestion: str


class ImprovementSuggestion(BaseModel):
    title: str
    category: str = "maintainability"  # "security" | "performance" | "architecture" | "testing" | "docs" | "maintainability"
    priority: str = "medium"  # "high" | "medium" | "low"
    description: str
    benefit: str


class KeyModuleItem(BaseModel):
    path: str
    role: str


class DocumentationSection(BaseModel):
    overview: str
    setup_steps: list[str] = Field(default_factory=list)
    key_modules: list[KeyModuleItem] = Field(default_factory=list)
    usage_notes: str = ""


class ArchitectureComponent(BaseModel):
    name: str
    role: str
    files: list[str] = Field(default_factory=list)


class ArchitectureSection(BaseModel):
    summary: str
    style: str = "Unknown"
    components: list[ArchitectureComponent] = Field(default_factory=list)
    data_flow: list[str] = Field(default_factory=list)
    mermaid_diagram: str


class AnalysisUsage(BaseModel):
    model: str
    llm_calls: int = 0
    prompt_chars: int = 0
    static_dependencies_found: int = 0
    static_endpoints_found: int = 0
    warnings: list[str] = Field(default_factory=list)


class RepoAnalysisReport(BaseModel):
    analysis_id: Optional[str] = None
    commit_sha: Optional[str] = None
    cache_hit: bool = False
    served_from: str = "gemini"  # "gemini" | "memory" | "mongodb"
    saved_to_db: bool = False
    analyzed_at: str
    metadata: RepoMetadata
    stats: RepoFilterStats
    languages: dict[str, int] = Field(default_factory=dict)
    file_tree: list[str] = Field(default_factory=list)
    architecture: ArchitectureSection
    dependencies: list[DependencyItem] = Field(default_factory=list)
    api_endpoints: list[ApiEndpointItem] = Field(default_factory=list)
    likely_bugs: list[BugFinding] = Field(default_factory=list)
    documentation: DocumentationSection
    improvements: list[ImprovementSuggestion] = Field(default_factory=list)
    usage: AnalysisUsage
    rate_limit: RateLimitInfo = Field(default_factory=RateLimitInfo)


# --- Phase 3: Saved Analyses (MongoDB) Schemas ---


class SavedAnalysisSummary(BaseModel):
    id: str
    repo_full_name: str
    repo_url: str
    branch: str
    commit_sha: str
    model: str
    analyzed_at: str
    architecture_style: str = "Unknown"
    summary: str = ""
    counts: dict[str, int] = Field(default_factory=dict)


class SavedAnalysisListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[SavedAnalysisSummary] = Field(default_factory=list)


class DeleteAnalysisResponse(BaseModel):
    deleted: bool
    id: str
    repo_full_name: Optional[str] = None
    commit_sha: Optional[str] = None

