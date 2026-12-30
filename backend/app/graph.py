"""LangGraph workflow for RepoMind AI repository analysis.

Graph flow (2 Gemini calls per uncached repo to stay within free-tier limits):
  fetch_repo -> static_extract -> generate_architecture -> review_and_enrich -> assemble_report
"""

import re
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from app.cache import TTLCache
from app.config import Settings
from app.github_client import GitHubClient, parse_github_url
from app.llm_client import GeminiJSONClient
from app.schemas import (
    AnalysisUsage,
    ApiEndpointItem,
    ArchitectureComponent,
    ArchitectureSection,
    BugFinding,
    DependencyItem,
    DocumentationSection,
    ImprovementSuggestion,
    KeyModuleItem,
    RateLimitInfo,
    RepoAnalysisReport,
    RepoMetadata,
    RepoSnapshot,
)
from app.static_analyzer import StaticExtractionResult, extract_static_facts

_MERMAID_FENCE_RE = re.compile(r"```(?:mermaid)?\s*([\s\S]*?)```", re.IGNORECASE)
_VALID_MERMAID_PREFIXES = (
    "flowchart ",
    "flowchart\n",
    "graph ",
    "graph\n",
    "sequencediagram",
    "classdiagram",
    "statediagram",
    "erdiagram",
)


# --- Internal structured output schemas for each LangGraph LLM node ---


class _ArchitectureAndDocsOutput(BaseModel):
    architecture_summary: str
    architecture_style: str = "Modular Application"
    components: list[ArchitectureComponent] = Field(default_factory=list)
    data_flow: list[str] = Field(default_factory=list)
    mermaid_diagram: str
    documentation_overview: str
    setup_steps: list[str] = Field(default_factory=list)
    key_modules: list[KeyModuleItem] = Field(default_factory=list)
    usage_notes: str = ""


class _DependencyNote(BaseModel):
    name: str
    purpose: str
    ecosystem: str = "unknown"
    version: Optional[str] = None
    kind: str = "runtime"


class _ReviewAndEnrichOutput(BaseModel):
    likely_bugs: list[BugFinding] = Field(default_factory=list)
    improvements: list[ImprovementSuggestion] = Field(default_factory=list)
    dependency_notes: list[_DependencyNote] = Field(default_factory=list)
    additional_endpoints: list[ApiEndpointItem] = Field(default_factory=list)


# --- LangGraph State ---


class AnalysisState(TypedDict, total=False):
    repo_url: str
    force_refresh: bool
    preloaded_metadata: RepoMetadata
    commit_sha: Optional[str]
    initial_rate_limit: RateLimitInfo
    snapshot: RepoSnapshot
    static_facts: StaticExtractionResult
    source_bundle: str
    arch_output: _ArchitectureAndDocsOutput
    review_output: _ReviewAndEnrichOutput
    llm_calls: int
    prompt_chars: int
    warnings: list[str]
    report: RepoAnalysisReport


# --- Prompt & Sanitization Helpers ---


def _snapshot_cache_key(owner: str, repo: str, ref: str | None) -> str:
    return f"snapshot:{owner.lower()}/{repo.lower()}@{(ref or 'DEFAULT').lower()}"


def _build_source_bundle(snapshot: RepoSnapshot, max_chars: int) -> str:
    """Pack filtered repo files into a compact prompt bundle within max_chars."""
    parts: list[str] = []
    used = 0
    remaining = max(2000, max_chars)

    for rf in snapshot.files:
        if not rf.content:
            continue
        header = f"\n--- FILE: {rf.path} ({rf.category}, {rf.language}) ---\n"
        # Cap individual huge files so one file doesn't crowd out the rest
        per_file_cap = min(remaining - len(header), max(2500, max_chars // 4))
        if per_file_cap < 200:
            break
        snippet = rf.content
        truncated_note = ""
        if len(snippet) > per_file_cap:
            snippet = snippet[:per_file_cap]
            truncated_note = "\n...[truncated for free-tier token budget]...\n"
        block = f"{header}{snippet}{truncated_note}"
        if len(block) > remaining:
            break
        parts.append(block)
        used += len(block)
        remaining -= len(block)
        if remaining < 300:
            break

    return "".join(parts)


def _format_static_summary(facts: StaticExtractionResult) -> str:
    dep_lines = [
        f"- {d.name} ({d.version or 'unpinned'}, {d.ecosystem}, {d.kind})"
        for d in facts.dependencies[:40]
    ]
    ep_lines = [
        f"- {e.method} {e.path} (handler={e.handler or '?'}, file={e.file or '?'}, fw={e.framework or '?'})"
        for e in facts.api_endpoints[:40]
    ]
    imp_lines = [
        f"- {path}: {', '.join(imps[:10])}"
        for path, imps in list(facts.imports_by_file.items())[:25]
    ]
    return (
        "Static Dependencies:\n"
        + ("\n".join(dep_lines) if dep_lines else "(none detected statically)")
        + "\n\nStatic API Endpoints:\n"
        + ("\n".join(ep_lines) if ep_lines else "(none detected statically)")
        + "\n\nImports per File:\n"
        + ("\n".join(imp_lines) if imp_lines else "(none)")
    )


def _sanitize_mermaid(raw: str, fallback_title: str) -> str:
    """Clean LLM Mermaid output so it renders reliably in Mermaid v10+."""
    text = (raw or "").strip()
    fence = _MERMAID_FENCE_RE.search(text)
    if fence:
        text = fence.group(1).strip()

    # Remove stray backticks or HTML line breaks that break strict parsers
    text = text.replace("```", "").replace("<br/>", " ").replace("<br>", " ").strip()
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    if not lines:
        safe = re.sub(r"[^A-Za-z0-9 _.-]", "", fallback_title)[:40] or "Repository"
        return f'flowchart TD\n    A["{safe}"] --> B["Core Modules"]'

    cleaned = "\n".join(lines)
    if not cleaned.lower().startswith(_VALID_MERMAID_PREFIXES):
        cleaned = f"flowchart TD\n{cleaned}"

    return cleaned


def _merge_dependencies(
    static_deps: list[DependencyItem], notes: list[_DependencyNote]
) -> list[DependencyItem]:
    merged: dict[str, DependencyItem] = {d.name.lower(): d.model_copy() for d in static_deps}
    for note in notes:
        key = note.name.strip().lower()
        if not key:
            continue
        if key in merged:
            if not merged[key].purpose and note.purpose:
                merged[key].purpose = note.purpose
        else:
            merged[key] = DependencyItem(
                name=note.name.strip(),
                version=note.version,
                ecosystem=note.ecosystem or "unknown",
                kind=note.kind or "runtime",
                purpose=note.purpose,
            )
    return list(merged.values())


def _merge_endpoints(
    static_eps: list[ApiEndpointItem], llm_eps: list[ApiEndpointItem]
) -> list[ApiEndpointItem]:
    merged: dict[tuple[str, str], ApiEndpointItem] = {}
    for ep in [*static_eps, *llm_eps]:
        path = (ep.path or "/").strip()
        if not path.startswith("/"):
            path = f"/{path}"
        method = (ep.method or "ANY").strip().upper()
        key = (method, path)
        existing = merged.get(key)
        if existing is None:
            merged[key] = ep.model_copy(update={"method": method, "path": path})
        else:
            if not existing.handler and ep.handler:
                existing.handler = ep.handler
            if not existing.file and ep.file:
                existing.file = ep.file
            if not existing.framework and ep.framework:
                existing.framework = ep.framework
            if not existing.summary and ep.summary:
                existing.summary = ep.summary
    return list(merged.values())


def _normalize_severity(val: str) -> str:
    lower = (val or "medium").lower().strip()
    return lower if lower in {"high", "medium", "low"} else "medium"


# --- Graph Builder ---


def build_analysis_graph(
    settings: Settings,
    github_client: GitHubClient,
    llm_client: GeminiJSONClient,
    snapshot_cache: TTLCache,
):
    async def fetch_repo_node(state: AnalysisState) -> AnalysisState:
        repo_url = state["repo_url"]
        force_refresh = state.get("force_refresh", False)
        preloaded_metadata = state.get("preloaded_metadata")
        commit_sha = state.get("commit_sha")
        initial_rate_limit = state.get("initial_rate_limit")
        parsed = parse_github_url(repo_url)

        key = (
            _snapshot_cache_key(preloaded_metadata.owner, preloaded_metadata.name, commit_sha)
            if (preloaded_metadata is not None and commit_sha)
            else _snapshot_cache_key(parsed.owner, parsed.repo, parsed.branch)
        )

        if not force_refresh:
            cached = snapshot_cache.get(key)
            if cached is not None:
                return {"snapshot": cached}

        snapshot = await github_client.fetch_repo_snapshot(
            repo_url,
            preloaded_metadata=preloaded_metadata,
            commit_sha=commit_sha,
            initial_rate_limit=initial_rate_limit,
        )
        snapshot_cache.set(key, snapshot)
        if snapshot.metadata.commit_sha:
            commit_key = _snapshot_cache_key(
                snapshot.metadata.owner,
                snapshot.metadata.name,
                snapshot.metadata.commit_sha,
            )
            snapshot_cache.set(commit_key, snapshot)
        elif parsed.branch is None:
            resolved_key = _snapshot_cache_key(
                snapshot.metadata.owner,
                snapshot.metadata.name,
                snapshot.metadata.requested_branch,
            )
            snapshot_cache.set(resolved_key, snapshot)

        return {"snapshot": snapshot}

    async def static_extract_node(state: AnalysisState) -> AnalysisState:
        snapshot = state["snapshot"]
        facts = extract_static_facts(snapshot)
        source_bundle = _build_source_bundle(snapshot, settings.llm_max_source_chars)
        warnings = list(state.get("warnings") or [])
        warnings.extend(facts.warnings)
        if snapshot.stats.skipped_reasons.get("max_files_cap"):
            warnings.append(
                f"Analyzed top {snapshot.stats.fetched_files} prioritized files "
                f"to stay within free-tier limits."
            )
        return {
            "static_facts": facts,
            "source_bundle": source_bundle,
            "llm_calls": 0,
            "prompt_chars": 0,
            "warnings": warnings,
        }

    async def generate_architecture_node(state: AnalysisState) -> AnalysisState:
        snapshot = state["snapshot"]
        facts = state["static_facts"]
        meta = snapshot.metadata

        system_prompt = (
            "You are RepoMind AI, a senior software architect. "
            "Analyze ONLY the provided static repository text (never assume unprovided code). "
            "Return strictly valid JSON with these exact keys:\n"
            "{\n"
            '  "architecture_summary": "concise 2-4 sentence summary",\n'
            '  "architecture_style": "e.g. REST API, CLI Tool, Python Library, Full-Stack App",\n'
            '  "components": [{"name": "...", "role": "...", "files": ["..."]}],\n'
            '  "data_flow": ["step 1", "step 2"],\n'
            '  "mermaid_diagram": "valid Mermaid flowchart TD diagram with NO markdown fences; quote labels containing special chars like parentheses or slashes",\n'
            '  "documentation_overview": "clear README-style overview",\n'
            '  "setup_steps": ["command or step"],\n'
            '  "key_modules": [{"path": "...", "role": "..."}],\n'
            '  "usage_notes": "brief practical usage notes"\n'
            "}\n"
            "Keep mermaid_diagram compact (5-12 nodes), valid Mermaid syntax starting with 'flowchart TD'."
        )

        user_prompt = (
            f"Repository: {meta.full_name} ({meta.url})\n"
            f"Description: {meta.description or 'N/A'}\n"
            f"Languages: {snapshot.languages}\n"
            f"Tree (sample): {snapshot.file_tree[:100]}\n\n"
            f"{_format_static_summary(facts)}\n\n"
            f"Source Files:\n{state['source_bundle']}"
        )

        output = await llm_client.invoke_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            schema_cls=_ArchitectureAndDocsOutput,
        )

        return {
            "arch_output": output,
            "llm_calls": state.get("llm_calls", 0) + 1,
            "prompt_chars": state.get("prompt_chars", 0) + len(system_prompt) + len(user_prompt),
        }

    async def review_and_enrich_node(state: AnalysisState) -> AnalysisState:
        snapshot = state["snapshot"]
        facts = state["static_facts"]
        arch = state["arch_output"]
        meta = snapshot.metadata

        system_prompt = (
            "You are RepoMind AI, a careful code reviewer and security engineer. "
            "Review ONLY the provided repository text. Do not invent fake bugs—report real, "
            "evidence-backed likely bugs, edge cases, security/reliability risks, and practical improvements. "
            "Return strictly valid JSON with these exact keys:\n"
            "{\n"
            '  "likely_bugs": [{"title": "...", "severity": "high|medium|low", "file": "...", "line_hint": "...", "description": "...", "fix_suggestion": "..."}],\n'
            '  "improvements": [{"title": "...", "category": "security|performance|architecture|testing|docs|maintainability", "priority": "high|medium|low", "description": "...", "benefit": "..."}],\n'
            '  "dependency_notes": [{"name": "exact package name", "purpose": "short role", "ecosystem": "python|javascript|unknown", "version": null, "kind": "runtime|dev"}],\n'
            '  "additional_endpoints": [{"method": "GET|POST|ANY", "path": "/...", "handler": "...", "file": "...", "framework": "...", "summary": "brief purpose"}]\n'
            "}\n"
            "Also provide brief 'summary' for known static endpoints via additional_endpoints if helpful."
        )

        user_prompt = (
            f"Repository: {meta.full_name}\n"
            f"Architecture Summary: {arch.architecture_summary}\n\n"
            f"{_format_static_summary(facts)}\n\n"
            f"Source Files:\n{state['source_bundle']}"
        )

        output = await llm_client.invoke_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            schema_cls=_ReviewAndEnrichOutput,
        )

        return {
            "review_output": output,
            "llm_calls": state.get("llm_calls", 0) + 1,
            "prompt_chars": state.get("prompt_chars", 0) + len(system_prompt) + len(user_prompt),
        }

    async def assemble_report_node(state: AnalysisState) -> AnalysisState:
        snapshot = state["snapshot"]
        facts = state["static_facts"]
        arch = state["arch_output"]
        review = state["review_output"]

        mermaid = _sanitize_mermaid(arch.mermaid_diagram, snapshot.metadata.full_name)
        dependencies = _merge_dependencies(facts.dependencies, review.dependency_notes)
        endpoints = _merge_endpoints(facts.api_endpoints, review.additional_endpoints)

        bugs = [
            b.model_copy(update={"severity": _normalize_severity(b.severity)})
            for b in review.likely_bugs
        ]
        improvements = [
            imp.model_copy(update={"priority": _normalize_severity(imp.priority)})
            for imp in review.improvements
        ]

        report = RepoAnalysisReport(
            commit_sha=snapshot.metadata.commit_sha,
            cache_hit=False,
            served_from="gemini",
            saved_to_db=False,
            analyzed_at=datetime.now(tz=timezone.utc).isoformat(),
            metadata=snapshot.metadata,
            stats=snapshot.stats,
            languages=snapshot.languages,
            file_tree=snapshot.file_tree,
            architecture=ArchitectureSection(
                summary=arch.architecture_summary,
                style=arch.architecture_style,
                components=arch.components,
                data_flow=arch.data_flow,
                mermaid_diagram=mermaid,
            ),
            dependencies=dependencies,
            api_endpoints=endpoints,
            likely_bugs=bugs,
            documentation=DocumentationSection(
                overview=arch.documentation_overview,
                setup_steps=arch.setup_steps,
                key_modules=arch.key_modules,
                usage_notes=arch.usage_notes,
            ),
            improvements=improvements,
            usage=AnalysisUsage(
                model=settings.gemini_model,
                llm_calls=state.get("llm_calls", 0),
                prompt_chars=state.get("prompt_chars", 0),
                static_dependencies_found=len(facts.dependencies),
                static_endpoints_found=len(facts.api_endpoints),
                warnings=state.get("warnings") or [],
            ),
            rate_limit=snapshot.rate_limit,
        )
        return {"report": report}

    workflow = StateGraph(AnalysisState)
    workflow.add_node("fetch_repo", fetch_repo_node)
    workflow.add_node("static_extract", static_extract_node)
    workflow.add_node("generate_architecture", generate_architecture_node)
    workflow.add_node("review_and_enrich", review_and_enrich_node)
    workflow.add_node("assemble_report", assemble_report_node)

    workflow.add_edge(START, "fetch_repo")
    workflow.add_edge("fetch_repo", "static_extract")
    workflow.add_edge("static_extract", "generate_architecture")
    workflow.add_edge("generate_architecture", "review_and_enrich")
    workflow.add_edge("review_and_enrich", "assemble_report")
    workflow.add_edge("assemble_report", END)

    return workflow.compile()
