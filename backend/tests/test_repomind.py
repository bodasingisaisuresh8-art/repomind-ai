"""Basic unit and API tests for RepoMind AI.

All tests are offline and deterministic: no live GitHub or Gemini API calls are made,
and no API keys are read or required.
"""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.cache import TTLCache
from app.config import Settings
from app.github_client import (
    InvalidRepoURLError,
    _classify_file,
    parse_github_url,
)
from app.graph import _sanitize_mermaid
from app.llm_client import extract_json_object
from app.main import app, cache
from app.schemas import (
    AnalysisUsage,
    ArchitectureSection,
    DocumentationSection,
    RateLimitInfo,
    RepoAnalysisReport,
    RepoFile,
    RepoFilterStats,
    RepoMetadata,
    RepoSnapshot,
    SavedAnalysisListResponse,
    SavedAnalysisSummary,
)
from app.static_analyzer import extract_static_facts
from app.storage import MongoAnalysisStore, StorageUnavailableError


def _make_sample_report(
    full_name: str = "demo-org/demo-app",
    commit_sha: str = "abc1234567890def1234567890abcdef12345678",
    analysis_id: str = "65f000000000000000000001",
) -> RepoAnalysisReport:
    owner, name = full_name.split("/")
    return RepoAnalysisReport(
        analysis_id=analysis_id,
        commit_sha=commit_sha,
        cache_hit=False,
        served_from="mongodb",
        saved_to_db=True,
        analyzed_at="2026-12-30T05:00:00+00:00",
        metadata=RepoMetadata(
            owner=owner,
            name=name,
            full_name=full_name,
            url=f"https://github.com/{full_name}",
            description="Sample repo for unit testing",
            default_branch="main",
            requested_branch="main",
            commit_sha=commit_sha,
            primary_language="Python",
            stars=42,
        ),
        stats=RepoFilterStats(
            total_tree_entries=5,
            total_blobs=4,
            selected_files=2,
            fetched_files=2,
            skipped_files=2,
            total_chars_fetched=400,
        ),
        languages={"Python": 2},
        file_tree=["requirements.txt", "main.py"],
        architecture=ArchitectureSection(
            summary="Small FastAPI demo service.",
            style="REST API",
            mermaid_diagram='flowchart TD\n  A["Client"] --> B["FastAPI"]',
        ),
        documentation=DocumentationSection(overview="Overview text."),
        usage=AnalysisUsage(model="gemini-3.5-flash-lite", llm_calls=2, prompt_chars=500),
    )


class TestGitHubParsingAndFiltering(unittest.TestCase):
    def test_parse_valid_repo_urls(self) -> None:
        parsed = parse_github_url("https://github.com/pallets/click")
        self.assertEqual(parsed.owner, "pallets")
        self.assertEqual(parsed.repo, "click")
        self.assertIsNone(parsed.branch)

        parsed_git = parse_github_url("github.com/pallets/flask.git")
        self.assertEqual(parsed_git.owner, "pallets")
        self.assertEqual(parsed_git.repo, "flask")

        parsed_branch = parse_github_url("https://github.com/org/repo/tree/feature/api")
        self.assertEqual(parsed_branch.branch, "feature/api")

    def test_parse_invalid_repo_urls(self) -> None:
        for bad in ("", "https://gitlab.com/a/b", "https://github.com/onlyowner"):
            with self.assertRaises(InvalidRepoURLError):
                parse_github_url(bad)

    def test_classify_files(self) -> None:
        self.assertEqual(_classify_file("requirements.txt")[0], "manifest")
        self.assertEqual(_classify_file("README.md")[0], "doc")
        self.assertEqual(_classify_file("app/main.py"), ("source", "Python", None))
        self.assertEqual(_classify_file("tests/test_app.py")[0], "test")
        self.assertEqual(_classify_file("node_modules/pkg/index.js")[2], "ignored_directory")
        self.assertEqual(_classify_file("package-lock.json")[2], "ignored_filename")
        self.assertEqual(_classify_file("logo.png")[2], "binary_or_generated")


class TestStaticAnalyzerAndHelpers(unittest.TestCase):
    def test_extract_python_and_js_facts(self) -> None:
        meta = RepoMetadata(
            owner="demo",
            name="api",
            full_name="demo/api",
            url="https://github.com/demo/api",
            default_branch="main",
            requested_branch="main",
        )
        snapshot = RepoSnapshot(
            metadata=meta,
            stats=RepoFilterStats(
                total_tree_entries=3,
                total_blobs=3,
                selected_files=3,
                fetched_files=3,
                skipped_files=0,
                total_chars_fetched=300,
            ),
            files=[
                RepoFile(
                    path="requirements.txt",
                    size=50,
                    category="manifest",
                    language="Text",
                    content="fastapi>=0.115.0\npymongo>=4.10.0\n",
                ),
                RepoFile(
                    path="main.py",
                    size=120,
                    category="source",
                    language="Python",
                    content=(
                        "from fastapi import FastAPI\n"
                        "app = FastAPI()\n"
                        "@app.get('/items')\n"
                        "def list_items():\n"
                        "    return []\n"
                    ),
                ),
                RepoFile(
                    path="server.js",
                    size=90,
                    category="source",
                    language="JavaScript",
                    content=(
                        "import express from 'express';\n"
                        "app.post('/login', (req, res) => res.send('ok'));\n"
                    ),
                ),
            ],
        )

        facts = extract_static_facts(snapshot)
        dep_names = {d.name.lower() for d in facts.dependencies}
        self.assertIn("fastapi", dep_names)
        self.assertIn("pymongo", dep_names)

        endpoints = {(e.method, e.path) for e in facts.api_endpoints}
        self.assertIn(("GET", "/items"), endpoints)
        self.assertIn(("POST", "/login"), endpoints)

    def test_extract_json_object(self) -> None:
        self.assertEqual(extract_json_object('{"ok": true}'), {"ok": True})
        self.assertEqual(extract_json_object('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(extract_json_object('Here you go: {"b": 2} done'), {"b": 2})
        with self.assertRaises(ValueError):
            extract_json_object("no json here")

    def test_sanitize_mermaid(self) -> None:
        fenced = '```mermaid\nflowchart TD\nA["Start"] --> B["End"]\n```'
        cleaned = _sanitize_mermaid(fenced, "demo/repo")
        self.assertTrue(cleaned.startswith("flowchart TD"))
        self.assertNotIn("```", cleaned)

        fallback = _sanitize_mermaid("", "demo/repo")
        self.assertTrue(fallback.startswith("flowchart TD"))

    def test_ttl_cache_operations(self) -> None:
        c = TTLCache(ttl_seconds=60, max_size=2)
        c.set("k1", "v1")
        self.assertEqual(c.get("k1"), "v1")
        self.assertIsNone(c.get("missing"))
        c.delete("k1")
        self.assertIsNone(c.get("k1"))
        c.set("a", 1)
        c.set("b", 2)
        c.clear()
        self.assertEqual(c.stats()["entries"], 0)


class TestMongoFallback(unittest.TestCase):
    def test_mongo_unavailable_degrades_gracefully(self) -> None:
        async def run() -> None:
            down_settings = Settings(
                mongodb_uri="mongodb://127.0.0.1:27099",
                mongodb_timeout_ms=400,
            )
            store = MongoAnalysisStore(down_settings)
            try:
                ping = await store.ping()
                self.assertFalse(ping["connected"])
                self.assertIsNone(
                    await store.get_by_repo_commit("demo/repo", "abc1234")
                )
                sample = _make_sample_report()
                saved = await store.save_report(sample)
                self.assertFalse(saved.saved_to_db)
                self.assertTrue(
                    any("MongoDB" in w for w in saved.usage.warnings)
                )
                with self.assertRaises(StorageUnavailableError):
                    await store.list_analyses()
            finally:
                store.close()

        asyncio.run(run())


class TestAPIEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.sample_report = _make_sample_report()

    def test_root_and_health(self) -> None:
        with patch(
            "app.main.storage.ping",
            new=AsyncMock(return_value={"connected": True, "count": 3, "error": None}),
        ):
            with TestClient(app) as client:
                r = client.get("/")
                self.assertEqual(r.status_code, 200)
                self.assertIn("docs", r.json())

                h = client.get("/health")
                self.assertEqual(h.status_code, 200)
                data = h.json()
                self.assertEqual(data["status"], "ok")
                self.assertTrue(data["mongodb_connected"])
                self.assertEqual(data["saved_analyses_count"], 3)

    def test_analyze_rejects_invalid_url(self) -> None:
        with patch(
            "app.main.storage.ping",
            new=AsyncMock(return_value={"connected": False, "count": None, "error": "down"}),
        ):
            with TestClient(app) as client:
                resp = client.post(
                    "/api/v1/analyze",
                    json={"repo_url": "https://example.com/not-github/repo"},
                )
                self.assertEqual(resp.status_code, 400)

    def test_analyze_reuses_saved_mongodb_report_without_calling_gemini(self) -> None:
        meta = self.sample_report.metadata
        sha = self.sample_report.commit_sha

        with (
            patch(
                "app.main.storage.ping",
                new=AsyncMock(return_value={"connected": True, "count": 1, "error": None}),
            ),
            patch(
                "app.main.github_client.resolve_repo_head",
                new=AsyncMock(return_value=(meta, sha, RateLimitInfo(remaining=50, limit=60))),
            ),
            patch(
                "app.main.storage.get_by_repo_commit",
                new=AsyncMock(return_value=self.sample_report),
            ),
            patch(
                "app.main.analysis_graph.ainvoke",
                new=AsyncMock(side_effect=AssertionError("Gemini pipeline should not run on DB hit")),
            ) as mock_graph,
        ):
            with TestClient(app) as client:
                resp = client.post(
                    "/api/v1/analyze",
                    json={"repo_url": meta.url},
                )
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertTrue(body["cache_hit"])
                self.assertEqual(body["served_from"], "mongodb")
                self.assertTrue(body["saved_to_db"])
                self.assertEqual(body["commit_sha"], sha)
                mock_graph.assert_not_awaited()

    def test_saved_analyses_list_view_delete_and_503(self) -> None:
        summary = SavedAnalysisSummary(
            id=self.sample_report.analysis_id,
            repo_full_name=self.sample_report.metadata.full_name,
            repo_url=self.sample_report.metadata.url,
            branch="main",
            commit_sha=self.sample_report.commit_sha,
            model="gemini-3.5-flash-lite",
            analyzed_at=self.sample_report.analyzed_at,
            architecture_style="REST API",
            summary="Small FastAPI demo service.",
            counts={"dependencies": 0, "api_endpoints": 0, "likely_bugs": 0, "improvements": 0},
        )
        list_resp = SavedAnalysisListResponse(total=1, limit=20, offset=0, items=[summary])

        with (
            patch(
                "app.main.storage.ping",
                new=AsyncMock(return_value={"connected": True, "count": 1, "error": None}),
            ),
            patch("app.main.storage.list_analyses", new=AsyncMock(return_value=list_resp)),
            patch("app.main.storage.get_by_id", new=AsyncMock(return_value=self.sample_report)),
            patch(
                "app.main.storage.delete_by_id",
                new=AsyncMock(
                    return_value={
                        "id": self.sample_report.analysis_id,
                        "repo_key": self.sample_report.metadata.full_name.lower(),
                        "repo_full_name": self.sample_report.metadata.full_name,
                        "commit_sha": self.sample_report.commit_sha,
                        "branch": "main",
                    }
                ),
            ),
        ):
            with TestClient(app) as client:
                lst = client.get("/api/v1/analyses")
                self.assertEqual(lst.status_code, 200)
                self.assertEqual(lst.json()["total"], 1)

                view = client.get(f"/api/v1/analyses/{self.sample_report.analysis_id}")
                self.assertEqual(view.status_code, 200)
                self.assertEqual(view.json()["analysis_id"], self.sample_report.analysis_id)

                deleted = client.delete(f"/api/v1/analyses/{self.sample_report.analysis_id}")
                self.assertEqual(deleted.status_code, 200)
                self.assertTrue(deleted.json()["deleted"])

        # Confirm clean 503 when MongoDB is unavailable
        with (
            patch(
                "app.main.storage.ping",
                new=AsyncMock(return_value={"connected": False, "count": None, "error": "down"}),
            ),
            patch(
                "app.main.storage.list_analyses",
                new=AsyncMock(side_effect=StorageUnavailableError("MongoDB is down")),
            ),
        ):
            with TestClient(app) as client:
                resp = client.get("/api/v1/analyses")
                self.assertEqual(resp.status_code, 503)


if __name__ == "__main__":
    unittest.main()
