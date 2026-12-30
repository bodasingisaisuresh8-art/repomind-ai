"""Local MongoDB persistence for RepoMind AI analysis reports (Phase 3).

Uses official free PyMongo driver executed via asyncio.to_thread so all
FastAPI routes stay non-blocking and compatible across Python 3.13+ on Windows.
Gracefully degrades when MongoDB is stopped so the app remains usable.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

from bson import ObjectId
from pymongo import DESCENDING, MongoClient, ReturnDocument
from pymongo.collection import Collection
from pymongo.errors import PyMongoError

from app.config import Settings
from app.schemas import (
    RepoAnalysisReport,
    SavedAnalysisListResponse,
    SavedAnalysisSummary,
)

logger = logging.getLogger(__name__)


class StorageUnavailableError(Exception):
    """Raised when a MongoDB-only endpoint is called while MongoDB is unreachable."""

    def __init__(self, message: str = "Local MongoDB is currently unavailable.") -> None:
        super().__init__(message)
        self.message = message


def _normalize_repo_key(repo_full_name: str) -> str:
    return repo_full_name.strip().lower()


def _summarize_doc(doc: dict[str, Any]) -> SavedAnalysisSummary:
    report_data = doc.get("report") or {}
    arch = report_data.get("architecture") or {}
    summary_text = str(arch.get("summary") or "")
    if len(summary_text) > 280:
        summary_text = f"{summary_text[:277]}..."

    counts = {
        "dependencies": len(report_data.get("dependencies") or []),
        "api_endpoints": len(report_data.get("api_endpoints") or []),
        "likely_bugs": len(report_data.get("likely_bugs") or []),
        "improvements": len(report_data.get("improvements") or []),
    }

    return SavedAnalysisSummary(
        id=str(doc["_id"]),
        repo_full_name=str(doc.get("repo_full_name") or ""),
        repo_url=str(doc.get("repo_url") or ""),
        branch=str(doc.get("branch") or ""),
        commit_sha=str(doc.get("commit_sha") or ""),
        model=str(doc.get("model") or ""),
        analyzed_at=str(doc.get("analyzed_at") or ""),
        architecture_style=str(arch.get("style") or "Unknown"),
        summary=summary_text,
        counts=counts,
    )


def _doc_to_report(doc: dict[str, Any], *, cache_hit: bool = False, served_from: str = "mongodb") -> RepoAnalysisReport:
    report_dict = dict(doc.get("report") or {})
    report = RepoAnalysisReport.model_validate(report_dict)
    commit_sha = doc.get("commit_sha") or report.commit_sha or report.metadata.commit_sha
    updated_meta = report.metadata.model_copy(update={"commit_sha": commit_sha})
    return report.model_copy(
        update={
            "analysis_id": str(doc["_id"]),
            "commit_sha": commit_sha,
            "metadata": updated_meta,
            "cache_hit": cache_hit,
            "served_from": served_from,
            "saved_to_db": True,
        }
    )


class MongoAnalysisStore:
    """Thread-safe local MongoDB repository for saved RepoAnalysisReport documents."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._timeout_ms = max(500, int(settings.mongodb_timeout_ms))
        self._client: MongoClient = MongoClient(
            settings.mongodb_uri,
            serverSelectionTimeoutMS=self._timeout_ms,
            connectTimeoutMS=self._timeout_ms,
            socketTimeoutMS=max(2000, self._timeout_ms * 2),
            retryWrites=True,
        )
        self._db = self._client[settings.mongodb_db_name]
        self._collection: Collection = self._db[settings.mongodb_collection_name]
        self._indexes_ensured = False

    def _ensure_indexes_sync(self) -> None:
        if self._indexes_ensured:
            return
        self._collection.create_index(
            [("repo_key", 1), ("commit_sha", 1)],
            unique=True,
            name="uniq_repo_commit",
        )
        self._collection.create_index(
            [("analyzed_at", DESCENDING)],
            name="idx_analyzed_at_desc",
        )
        self._indexes_ensured = True

    # --- Sync implementations executed in worker threads ---

    def _ping_sync(self) -> dict[str, Any]:
        try:
            self._client.admin.command("ping")
            self._ensure_indexes_sync()
            count = self._collection.count_documents({})
            return {"connected": True, "count": count, "error": None}
        except PyMongoError as exc:
            self._indexes_ensured = False
            return {"connected": False, "count": None, "error": str(exc)}

    def _get_by_repo_commit_sync(
        self, repo_full_name: str, commit_sha: str
    ) -> Optional[RepoAnalysisReport]:
        try:
            self._ensure_indexes_sync()
            doc = self._collection.find_one(
                {
                    "repo_key": _normalize_repo_key(repo_full_name),
                    "commit_sha": commit_sha.strip(),
                }
            )
            if doc is None:
                return None
            return _doc_to_report(doc, cache_hit=True, served_from="mongodb")
        except PyMongoError as exc:
            self._indexes_ensured = False
            logger.warning("MongoDB lookup skipped (unavailable): %s", exc)
            return None

    def _save_report_sync(self, report: RepoAnalysisReport) -> RepoAnalysisReport:
        commit_sha = (report.commit_sha or report.metadata.commit_sha or "").strip()
        if not commit_sha:
            # Never store unkeyed reports that cannot be tied to a specific commit
            return report.model_copy(update={"saved_to_db": False})

        repo_key = _normalize_repo_key(report.metadata.full_name)
        now_iso = datetime.now(tz=timezone.utc).isoformat()
        clean_meta = report.metadata.model_copy(update={"commit_sha": commit_sha})
        clean_report = report.model_copy(
            update={
                "metadata": clean_meta,
                "commit_sha": commit_sha,
                "cache_hit": False,
                "served_from": "gemini",
                "saved_to_db": True,
                "analysis_id": None,
            }
        )

        payload = {
            "repo_key": repo_key,
            "repo_full_name": report.metadata.full_name,
            "repo_url": report.metadata.url,
            "branch": report.metadata.requested_branch,
            "commit_sha": commit_sha,
            "model": report.usage.model,
            "analyzed_at": report.analyzed_at,
            "saved_at": now_iso,
            "report": clean_report.model_dump(mode="json"),
        }

        try:
            self._ensure_indexes_sync()
            doc = self._collection.find_one_and_update(
                {"repo_key": repo_key, "commit_sha": commit_sha},
                {"$set": payload},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
            saved_id = str(doc["_id"]) if doc and "_id" in doc else None
            return report.model_copy(
                update={
                    "analysis_id": saved_id,
                    "commit_sha": commit_sha,
                    "metadata": clean_meta,
                    "saved_to_db": True,
                }
            )
        except PyMongoError as exc:
            self._indexes_ensured = False
            logger.warning("MongoDB save skipped (unavailable): %s", exc)
            warnings = list(report.usage.warnings)
            note = "MongoDB is currently unavailable; this analysis was NOT persisted."
            if note not in warnings:
                warnings.append(note)
            return report.model_copy(
                update={
                    "commit_sha": commit_sha,
                    "metadata": clean_meta,
                    "saved_to_db": False,
                    "usage": report.usage.model_copy(update={"warnings": warnings}),
                }
            )

    def _list_analyses_sync(
        self, repo: Optional[str], limit: int, offset: int
    ) -> SavedAnalysisListResponse:
        query: dict[str, Any] = {}
        if repo and repo.strip():
            escaped = re.escape(repo.strip().lower())
            query["repo_key"] = {"$regex": escaped}

        try:
            self._ensure_indexes_sync()
            total = self._collection.count_documents(query)
            cursor = (
                self._collection.find(query)
                .sort("analyzed_at", DESCENDING)
                .skip(max(0, offset))
                .limit(max(1, min(100, limit)))
            )
            items = [_summarize_doc(doc) for doc in cursor]
            return SavedAnalysisListResponse(
                total=total,
                limit=limit,
                offset=offset,
                items=items,
            )
        except PyMongoError as exc:
            self._indexes_ensured = False
            logger.warning("MongoDB list failed (unavailable): %s", exc)
            raise StorageUnavailableError(
                "MongoDB is currently unavailable. Start the MongoDB service and try again."
            ) from exc

    def _get_by_id_sync(self, analysis_id: str) -> Optional[RepoAnalysisReport]:
        if not ObjectId.is_valid(analysis_id):
            return None
        try:
            self._ensure_indexes_sync()
            doc = self._collection.find_one({"_id": ObjectId(analysis_id)})
            if doc is None:
                return None
            return _doc_to_report(doc, cache_hit=True, served_from="mongodb")
        except PyMongoError as exc:
            self._indexes_ensured = False
            logger.warning("MongoDB get_by_id failed (unavailable): %s", exc)
            raise StorageUnavailableError(
                "MongoDB is currently unavailable. Start the MongoDB service and try again."
            ) from exc

    def _delete_by_id_sync(self, analysis_id: str) -> Optional[dict[str, str]]:
        if not ObjectId.is_valid(analysis_id):
            return None
        try:
            self._ensure_indexes_sync()
            doc = self._collection.find_one_and_delete({"_id": ObjectId(analysis_id)})
            if doc is None:
                return None
            return {
                "id": str(doc["_id"]),
                "repo_key": str(doc.get("repo_key") or ""),
                "repo_full_name": str(doc.get("repo_full_name") or ""),
                "commit_sha": str(doc.get("commit_sha") or ""),
                "branch": str(doc.get("branch") or ""),
            }
        except PyMongoError as exc:
            self._indexes_ensured = False
            logger.warning("MongoDB delete_by_id failed (unavailable): %s", exc)
            raise StorageUnavailableError(
                "MongoDB is currently unavailable. Start the MongoDB service and try again."
            ) from exc

    # --- Async public API ---

    async def ping(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._ping_sync)

    async def get_by_repo_commit(
        self, repo_full_name: str, commit_sha: str
    ) -> Optional[RepoAnalysisReport]:
        return await asyncio.to_thread(self._get_by_repo_commit_sync, repo_full_name, commit_sha)

    async def save_report(self, report: RepoAnalysisReport) -> RepoAnalysisReport:
        return await asyncio.to_thread(self._save_report_sync, report)

    async def list_analyses(
        self, repo: Optional[str] = None, limit: int = 20, offset: int = 0
    ) -> SavedAnalysisListResponse:
        return await asyncio.to_thread(self._list_analyses_sync, repo, limit, offset)

    async def get_by_id(self, analysis_id: str) -> Optional[RepoAnalysisReport]:
        return await asyncio.to_thread(self._get_by_id_sync, analysis_id)

    async def delete_by_id(self, analysis_id: str) -> Optional[dict[str, str]]:
        return await asyncio.to_thread(self._delete_by_id_sync, analysis_id)

    def close(self) -> None:
        self._client.close()
