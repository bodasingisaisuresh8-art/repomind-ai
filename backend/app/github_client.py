import asyncio
import random
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Optional
from urllib.parse import quote, urlparse

import httpx

from app.config import Settings
from app.schemas import (
    RateLimitInfo,
    RepoFile,
    RepoFilterStats,
    RepoMetadata,
    RepoSnapshot,
)

GITHUB_API_BASE = "https://api.github.com"
GITHUB_RAW_BASE = "https://raw.githubusercontent.com"

_VALID_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_MAX_RETRY_WAIT_SECONDS = 10.0
_MAX_TREE_PATHS_RETURNED = 300
_MAX_CONCURRENT_RAW_FETCHES = 5

# Directories we always skip to save tokens and rate-limit budget
SKIP_DIRS = {
    ".git",
    ".github",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    ".env",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    "dist",
    "build",
    "out",
    "coverage",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".turbo",
    ".cache",
    ".parcel-cache",
    ".idea",
    ".vscode",
    "vendor",
    "target",
    "bin",
    "obj",
    "migrations",
    "static",
    "public",
    "assets",
    "images",
    "img",
    "media",
    "fonts",
    "icons",
    "locales",
    "fixtures",
    "snapshots",
    "__snapshots__",
}

# Lockfiles and generated/noisy filenames to skip
SKIP_FILENAMES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lockb",
    "poetry.lock",
    "uv.lock",
    "pipfile.lock",
    "composer.lock",
    "cargo.lock",
    "go.sum",
    ".ds_store",
    "thumbs.db",
    "license",
    "license.md",
    "license.txt",
    "changelog.md",
    "contributing.md",
    "code_of_conduct.md",
    ".gitignore",
    ".dockerignore",
    ".eslintrc",
    ".eslintrc.json",
    ".prettierrc",
    ".prettierrc.json",
}

SKIP_SUFFIXES = (
    ".min.js",
    ".min.mjs",
    ".min.css",
    ".bundle.js",
    ".map",
    ".pyc",
    ".pyo",
    ".pyd",
    ".so",
    ".dll",
    ".exe",
    ".dylib",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".7z",
    ".rar",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".otf",
    ".mp3",
    ".mp4",
    ".wav",
    ".mov",
    ".avi",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".pkl",
    ".pickle",
    ".parquet",
    ".csv",
    ".tsv",
    ".ipynb_checkpoints",
)

# High-value manifest/config/doc filenames (case-insensitive)
MANIFEST_FILENAMES = {
    "package.json",
    "pyproject.toml",
    "requirements.txt",
    "requirements-dev.txt",
    "setup.py",
    "setup.cfg",
    "pipfile",
}

CONFIG_FILENAMES = {
    "dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
    ".env.example",
    "vite.config.js",
    "vite.config.ts",
    "vite.config.mjs",
    "tsconfig.json",
    "next.config.js",
    "next.config.mjs",
    "next.config.ts",
    "alembic.ini",
}

DOC_FILENAMES = {
    "readme.md",
    "readme.rst",
    "readme.txt",
    "readme",
}

ALLOWED_CODE_EXTENSIONS: dict[str, str] = {
    ".py": "Python",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
}

ENTRYPOINT_NAMES = {
    "main.py",
    "app.py",
    "server.py",
    "asgi.py",
    "wsgi.py",
    "manage.py",
    "run.py",
    "index.py",
    "cli.py",
    "routes.py",
    "api.py",
    "urls.py",
    "views.py",
    "index.js",
    "app.js",
    "server.js",
    "main.js",
    "index.ts",
    "app.ts",
    "server.ts",
    "main.ts",
    "index.jsx",
    "app.jsx",
    "index.tsx",
    "app.tsx",
}

TEST_DIR_NAMES = {"test", "tests", "__tests__", "spec", "specs", "e2e"}


class GitHubClientError(Exception):
    """Base error for GitHub client failures."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class InvalidRepoURLError(GitHubClientError):
    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=400)


class RepoNotFoundError(GitHubClientError):
    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=404)


class RepoTooLargeError(GitHubClientError):
    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=413)


class GitHubRateLimitError(GitHubClientError):
    def __init__(self, message: str, reset_at: Optional[str] = None) -> None:
        super().__init__(message, status_code=429)
        self.reset_at = reset_at


@dataclass(frozen=True)
class ParsedRepoURL:
    owner: str
    repo: str
    branch: Optional[str] = None


def parse_github_url(raw_url: str) -> ParsedRepoURL:
    """Validate and parse a public GitHub repository URL."""
    url = raw_url.strip()
    if not url:
        raise InvalidRepoURLError("Repository URL cannot be empty.")

    # Allow missing scheme for convenience, e.g. github.com/owner/repo
    if url.startswith("github.com/") or url.startswith("www.github.com/"):
        url = f"https://{url}"

    parsed = urlparse(url)
    if parsed.scheme not in {"https", "http"}:
        raise InvalidRepoURLError("Only https://github.com/<owner>/<repo> URLs are supported.")

    host = parsed.netloc.lower()
    if host not in {"github.com", "www.github.com"}:
        raise InvalidRepoURLError("URL must point to github.com.")

    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        raise InvalidRepoURLError("URL must include both owner and repository name.")

    owner = parts[0]
    repo = parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]

    if not owner or not repo or ".." in (owner, repo):
        raise InvalidRepoURLError("Invalid repository owner or name.")
    if not _VALID_SEGMENT_RE.match(owner) or not _VALID_SEGMENT_RE.match(repo):
        raise InvalidRepoURLError("Repository owner or name contains unsupported characters.")

    branch: Optional[str] = None
    if len(parts) >= 4 and parts[2] == "tree":
        branch = "/".join(parts[3:])

    return ParsedRepoURL(owner=owner, repo=repo, branch=branch)


def _is_test_path(path: str) -> bool:
    lower_path = path.lower()
    posix = PurePosixPath(lower_path)
    parts = set(posix.parts[:-1])
    name = posix.name
    if parts & TEST_DIR_NAMES:
        return True
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or ".test." in name
        or ".spec." in name
    )


def _classify_file(path: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Return (category, language, skip_reason) for a repository file path."""
    lower_path = path.lower()
    posix = PurePosixPath(lower_path)
    dir_parts = posix.parts[:-1]
    filename = posix.name
    ext = posix.suffix

    if any(part in SKIP_DIRS for part in dir_parts):
        return None, None, "ignored_directory"

    if filename in SKIP_FILENAMES:
        return None, None, "ignored_filename"

    if lower_path.endswith(SKIP_SUFFIXES):
        return None, None, "binary_or_generated"

    if filename in MANIFEST_FILENAMES:
        lang = "JSON" if ext == ".json" else ("TOML" if ext == ".toml" else ("Python" if ext == ".py" else "Text"))
        return "manifest", lang, None

    if filename in DOC_FILENAMES:
        return "doc", "Markdown", None

    if filename in CONFIG_FILENAMES:
        if filename.startswith("docker"):
            lang = "Docker" if filename == "dockerfile" else "YAML"
        elif ext == ".json":
            lang = "JSON"
        elif ext in {".js", ".mjs", ".ts"}:
            lang = "TypeScript" if ext == ".ts" else "JavaScript"
        else:
            lang = "Config"
        return "config", lang, None

    if ext in ALLOWED_CODE_EXTENSIONS:
        lang = ALLOWED_CODE_EXTENSIONS[ext]
        if _is_test_path(path):
            return "test", lang, None
        return "source", lang, None

    return None, None, "unsupported_extension"


def _file_priority(path: str, category: str) -> tuple[int, int, str]:
    """Lower tuple sorts first: manifests -> docs -> entrypoints -> source -> config -> test."""
    posix = PurePosixPath(path.lower())
    filename = posix.name
    depth = len(posix.parts) - 1

    if category == "manifest":
        return (0, depth, path.lower())
    if category == "doc":
        return (1, depth, path.lower())
    if category == "source" and filename in ENTRYPOINT_NAMES:
        return (2, depth, path.lower())
    if category == "source":
        # Prefer backend/api/route/model/service files slightly when repos are dense
        api_hint = 0 if any(k in posix.parts for k in ("app", "src", "api", "routes", "routers", "services", "models")) else 1
        return (3 + api_hint, depth, path.lower())
    if category == "config":
        return (5, depth, path.lower())
    # Test files come last
    return (6, depth, path.lower())


def _extract_rate_limit(headers: httpx.Headers) -> RateLimitInfo:
    remaining_raw = headers.get("x-ratelimit-remaining")
    limit_raw = headers.get("x-ratelimit-limit")
    reset_raw = headers.get("x-ratelimit-reset")

    remaining = int(remaining_raw) if remaining_raw and remaining_raw.isdigit() else None
    limit = int(limit_raw) if limit_raw and limit_raw.isdigit() else None
    reset_at: Optional[str] = None
    if reset_raw and reset_raw.isdigit():
        reset_at = datetime.fromtimestamp(int(reset_raw), tz=timezone.utc).isoformat()

    return RateLimitInfo(remaining=remaining, limit=limit, reset_at=reset_at)


def _compute_retry_delay(attempt: int, headers: Optional[httpx.Headers] = None) -> Optional[float]:
    """Compute bounded retry delay, or None if the server asks to wait too long."""
    if headers is not None:
        retry_after = headers.get("retry-after")
        if retry_after:
            try:
                wait = float(retry_after)
                return wait if wait <= _MAX_RETRY_WAIT_SECONDS else None
            except ValueError:
                pass

        reset_raw = headers.get("x-ratelimit-reset")
        if reset_raw and reset_raw.isdigit():
            wait = max(0.0, int(reset_raw) - datetime.now(tz=timezone.utc).timestamp())
            if wait > _MAX_RETRY_WAIT_SECONDS:
                return None
            return wait + 0.25

    base = min(0.8 * (2 ** attempt), 6.0)
    return base + random.uniform(0.0, 0.35)


def _encode_path_segments(path: str) -> str:
    return "/".join(quote(seg, safe="") for seg in path.split("/"))


class GitHubClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.timeout = httpx.Timeout(settings.github_timeout_seconds)

    def _api_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "RepoMind-AI/0.1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.settings.has_github_token:
            headers["Authorization"] = f"Bearer {self.settings.github_token.strip()}"
        return headers

    def _raw_headers(self) -> dict[str, str]:
        headers = {"User-Agent": "RepoMind-AI/0.1.0"}
        if self.settings.has_github_token:
            headers["Authorization"] = f"Bearer {self.settings.github_token.strip()}"
        return headers

    async def _request_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        params: Optional[dict[str, str]] = None,
    ) -> httpx.Response:
        max_retries = max(0, self.settings.github_max_retries)
        last_error: Optional[Exception] = None

        for attempt in range(max_retries + 1):
            try:
                response = await client.get(url, headers=headers, params=params)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt >= max_retries:
                    break
                delay = _compute_retry_delay(attempt)
                await asyncio.sleep(delay or 1.0)
                continue

            status = response.status_code
            rate_info = _extract_rate_limit(response.headers)
            is_rate_limited = status == 429 or (
                status == 403
                and (
                    rate_info.remaining == 0
                    or "retry-after" in response.headers
                    or "rate limit" in response.text.lower()
                )
            )

            if is_rate_limited:
                delay = _compute_retry_delay(attempt, response.headers)
                if delay is None or attempt >= max_retries:
                    reset_msg = f" Reset at {rate_info.reset_at}." if rate_info.reset_at else ""
                    token_hint = (
                        ""
                        if self.settings.has_github_token
                        else " Tip: add a free GITHUB_TOKEN in .env to raise the limit from 60 to 5,000 req/hr."
                    )
                    raise GitHubRateLimitError(
                        f"GitHub API rate limit reached.{reset_msg}{token_hint}",
                        reset_at=rate_info.reset_at,
                    )
                await asyncio.sleep(delay)
                continue

            if status in {500, 502, 503, 504}:
                if attempt >= max_retries:
                    raise GitHubClientError(
                        f"GitHub returned temporary server error HTTP {status}.",
                        status_code=502,
                    )
                delay = _compute_retry_delay(attempt, response.headers)
                await asyncio.sleep(delay or 1.0)
                continue

            return response

        raise GitHubClientError(
            f"Failed to reach GitHub after {max_retries + 1} attempts: {last_error}",
            status_code=504,
        )

    async def _fetch_metadata_and_commit(
        self, client: httpx.AsyncClient, owner: str, repo: str, branch: Optional[str]
    ) -> tuple[RepoMetadata, Optional[str], RateLimitInfo]:
        # 1) Metadata (1 REST API call)
        meta_resp = await self._request_with_retry(
            client,
            f"{GITHUB_API_BASE}/repos/{owner}/{repo}",
            headers=self._api_headers(),
        )
        rate_limit = _extract_rate_limit(meta_resp.headers)

        if meta_resp.status_code == 404:
            raise RepoNotFoundError(
                f"Repository '{owner}/{repo}' was not found or is private."
            )
        if meta_resp.status_code >= 400:
            raise GitHubClientError(
                f"GitHub API error ({meta_resp.status_code}) while fetching repository metadata.",
                status_code=502,
            )

        meta_json = meta_resp.json()
        size_kb = int(meta_json.get("size", 0))
        if size_kb > self.settings.max_repo_size_kb:
            raise RepoTooLargeError(
                f"Repository size ({size_kb} KB) exceeds free-tier limit "
                f"({self.settings.max_repo_size_kb} KB). Please analyze a smaller repository."
            )

        default_branch = meta_json.get("default_branch") or "main"
        target_branch = branch or default_branch
        resolved_owner = meta_json["owner"]["login"]
        resolved_name = meta_json["name"]

        # 2) Resolve exact HEAD commit SHA for the target branch (1 REST API call)
        commit_headers = self._api_headers()
        commit_headers["Accept"] = "application/vnd.github.sha"
        encoded_branch = quote(target_branch, safe="")
        commit_resp = await self._request_with_retry(
            client,
            f"{GITHUB_API_BASE}/repos/{resolved_owner}/{resolved_name}/commits/{encoded_branch}",
            headers=commit_headers,
        )
        rate_limit = _extract_rate_limit(commit_resp.headers)

        commit_sha: Optional[str] = None
        if commit_resp.status_code == 200:
            candidate = commit_resp.text.strip()
            if re.fullmatch(r"[0-9a-fA-F]{7,64}", candidate):
                commit_sha = candidate.lower()
        elif commit_resp.status_code == 409:
            # Empty repository has no commits yet
            commit_sha = None
        elif commit_resp.status_code == 404:
            raise RepoNotFoundError(
                f"Branch or commit '{target_branch}' not found in '{meta_json['full_name']}'."
            )
        elif commit_resp.status_code == 422:
            raise RepoNotFoundError(
                f"Branch or commit '{target_branch}' could not be resolved in '{meta_json['full_name']}'."
            )
        elif commit_resp.status_code >= 400:
            raise GitHubClientError(
                f"GitHub API error ({commit_resp.status_code}) while resolving commit SHA.",
                status_code=502,
            )

        metadata = RepoMetadata(
            owner=resolved_owner,
            name=resolved_name,
            full_name=meta_json["full_name"],
            url=meta_json["html_url"],
            description=meta_json.get("description"),
            default_branch=default_branch,
            requested_branch=target_branch,
            commit_sha=commit_sha,
            primary_language=meta_json.get("language"),
            stars=int(meta_json.get("stargazers_count", 0)),
            forks=int(meta_json.get("forks_count", 0)),
            size_kb=size_kb,
            pushed_at=meta_json.get("pushed_at"),
            topics=meta_json.get("topics") or [],
        )
        return metadata, commit_sha, rate_limit

    async def resolve_repo_head(
        self, repo_url: str
    ) -> tuple[RepoMetadata, Optional[str], RateLimitInfo]:
        """Resolve canonical repository metadata and exact commit SHA for caching."""
        parsed = parse_github_url(repo_url)
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
            return await self._fetch_metadata_and_commit(
                client, parsed.owner, parsed.repo, parsed.branch
            )

    async def fetch_repo_snapshot(
        self,
        repo_url: str,
        *,
        preloaded_metadata: Optional[RepoMetadata] = None,
        commit_sha: Optional[str] = None,
        initial_rate_limit: Optional[RateLimitInfo] = None,
    ) -> RepoSnapshot:
        """Fetch repo metadata, filtered tree, and bounded source file contents."""
        parsed = parse_github_url(repo_url)
        owner, repo = parsed.owner, parsed.repo

        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
            if preloaded_metadata is not None:
                metadata = preloaded_metadata
                resolved_commit = commit_sha or metadata.commit_sha
                if resolved_commit and not metadata.commit_sha:
                    metadata = metadata.model_copy(update={"commit_sha": resolved_commit})
                rate_limit = initial_rate_limit or RateLimitInfo()
            else:
                metadata, resolved_commit, rate_limit = await self._fetch_metadata_and_commit(
                    client, owner, repo, parsed.branch
                )

            target_branch = metadata.requested_branch
            # Pin tree and raw fetches to exact commit SHA when known to prevent mid-fetch drift
            ref_for_fetch = resolved_commit or target_branch

            if resolved_commit is None and preloaded_metadata is not None:
                # Already known empty repo
                empty_stats = RepoFilterStats(
                    total_tree_entries=0,
                    total_blobs=0,
                    selected_files=0,
                    fetched_files=0,
                    skipped_files=0,
                    skipped_reasons={},
                    total_chars_fetched=0,
                    tree_truncated=False,
                )
                return RepoSnapshot(
                    metadata=metadata,
                    stats=empty_stats,
                    languages={},
                    file_tree=[],
                    files=[],
                    rate_limit=rate_limit,
                )

            # 2) Recursive file tree (1 REST API call)
            encoded_ref = quote(ref_for_fetch, safe="")
            tree_resp = await self._request_with_retry(
                client,
                f"{GITHUB_API_BASE}/repos/{metadata.owner}/{metadata.name}/git/trees/{encoded_ref}",
                headers=self._api_headers(),
                params={"recursive": "1"},
            )
            rate_limit = _extract_rate_limit(tree_resp.headers)

            if tree_resp.status_code == 404:
                raise RepoNotFoundError(
                    f"Branch or tree '{target_branch}' not found in '{metadata.full_name}'."
                )
            if tree_resp.status_code == 409:
                # Empty repository
                empty_stats = RepoFilterStats(
                    total_tree_entries=0,
                    total_blobs=0,
                    selected_files=0,
                    fetched_files=0,
                    skipped_files=0,
                    skipped_reasons={},
                    total_chars_fetched=0,
                    tree_truncated=False,
                )
                return RepoSnapshot(
                    metadata=metadata,
                    stats=empty_stats,
                    languages={},
                    file_tree=[],
                    files=[],
                    rate_limit=rate_limit,
                )
            if tree_resp.status_code >= 400:
                raise GitHubClientError(
                    f"GitHub API error ({tree_resp.status_code}) while fetching repository file tree.",
                    status_code=502,
                )

            tree_json = tree_resp.json()
            tree_entries = tree_json.get("tree") or []
            tree_truncated = bool(tree_json.get("truncated", False))

            skipped_reasons: Counter[str] = Counter()
            language_counts: Counter[str] = Counter()
            visible_tree_paths: list[str] = []
            candidates: list[tuple[tuple[int, int, str], str, int, str, str]] = []
            total_blobs = 0

            for entry in tree_entries:
                if entry.get("type") != "blob":
                    continue
                total_blobs += 1
                path = entry.get("path", "")
                size = int(entry.get("size") or 0)

                category, language, skip_reason = _classify_file(path)
                if skip_reason is not None or category is None or language is None:
                    skipped_reasons[skip_reason or "unknown"] += 1
                    continue

                if len(visible_tree_paths) < _MAX_TREE_PATHS_RETURNED:
                    visible_tree_paths.append(path)

                if category in {"source", "test"}:
                    language_counts[language] += 1

                if size > self.settings.max_file_size_bytes:
                    skipped_reasons["file_too_large"] += 1
                    continue

                priority = _file_priority(path, category)
                candidates.append((priority, path, size, category, language))

            candidates.sort(key=lambda item: item[0])
            selected = candidates[: self.settings.max_files_to_fetch]
            if len(candidates) > len(selected):
                skipped_reasons["max_files_cap"] += len(candidates) - len(selected)

            # 3) Fetch selected file contents from raw.githubusercontent.com (0 REST quota cost)
            semaphore = asyncio.Semaphore(_MAX_CONCURRENT_RAW_FETCHES)

            async def _fetch_raw(
                path: str, size: int, category: str, language: str
            ) -> Optional[RepoFile]:
                raw_url = (
                    f"{GITHUB_RAW_BASE}/{metadata.owner}/{metadata.name}/"
                    f"{_encode_path_segments(ref_for_fetch)}/{_encode_path_segments(path)}"
                )
                async with semaphore:
                    try:
                        resp = await self._request_with_retry(
                            client, raw_url, headers=self._raw_headers()
                        )
                    except GitHubClientError:
                        skipped_reasons["fetch_failed"] += 1
                        return None

                if resp.status_code != 200:
                    skipped_reasons["fetch_failed"] += 1
                    return None

                content_bytes = resp.content
                # Skip binary files masquerading with text extensions
                if b"\x00" in content_bytes[:2048]:
                    skipped_reasons["binary_content"] += 1
                    return None

                text = content_bytes.decode("utf-8", errors="replace")
                return RepoFile(
                    path=path,
                    size=size,
                    category=category,
                    language=language,
                    content=text,
                    truncated=False,
                )

            fetched_results = await asyncio.gather(
                *(_fetch_raw(path, size, cat, lang) for _, path, size, cat, lang in selected)
            )

            # Enforce total character budget across the fetched snapshot
            files: list[RepoFile] = []
            remaining_chars = self.settings.max_total_chars
            total_chars_fetched = 0

            for rf in fetched_results:
                if rf is None or rf.content is None:
                    continue
                if remaining_chars <= 0:
                    skipped_reasons["char_budget_cap"] += 1
                    continue
                if len(rf.content) > remaining_chars:
                    # Keep partial content only if meaningful (>= 400 chars)
                    if remaining_chars < 400:
                        skipped_reasons["char_budget_cap"] += 1
                        continue
                    rf.content = rf.content[:remaining_chars]
                    rf.truncated = True

                fetched_len = len(rf.content)
                total_chars_fetched += fetched_len
                remaining_chars -= fetched_len
                files.append(rf)

            stats = RepoFilterStats(
                total_tree_entries=len(tree_entries),
                total_blobs=total_blobs,
                selected_files=len(selected),
                fetched_files=len(files),
                skipped_files=sum(skipped_reasons.values()),
                skipped_reasons=dict(skipped_reasons),
                total_chars_fetched=total_chars_fetched,
                tree_truncated=tree_truncated,
            )

            return RepoSnapshot(
                cache_hit=False,
                metadata=metadata,
                stats=stats,
                languages=dict(language_counts.most_common()),
                file_tree=sorted(visible_tree_paths),
                files=files,
                rate_limit=rate_limit,
            )
