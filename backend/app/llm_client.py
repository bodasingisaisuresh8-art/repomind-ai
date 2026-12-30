"""Rate-limit-aware Gemini API client (free tier) using langchain-google-genai."""

import asyncio
import json
import random
import re
import time
from typing import Any, Optional, Type, TypeVar

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import BaseModel, ValidationError

from app.config import Settings

T = TypeVar("T", bound=BaseModel)

_MAX_RETRY_WAIT_SECONDS = 25.0
_RETRY_HINT_RE = re.compile(r"retry\s+(?:in|after)\s+([0-9]+(?:\.[0-9]+)?)\s*s", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


class GeminiClientError(Exception):
    """Base exception for Gemini LLM failures."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class GeminiConfigError(GeminiClientError):
    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=503)


class GeminiRateLimitError(GeminiClientError):
    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=429)


def _message_content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    return str(content)


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extract a JSON object from raw LLM text (handles optional markdown fences)."""
    text = raw_text.strip()
    if not text:
        raise ValueError("Empty response from Gemini.")

    # 1) Direct parse
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 2) Inside ```json ... ``` fence
    fence_match = _CODE_FENCE_RE.search(text)
    if fence_match:
        candidate = fence_match.group(1).strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    # 3) First '{' to last '}' slice
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidate = text[start : end + 1]
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed

    raise ValueError("Gemini did not return a valid JSON object.")


def _is_rate_limit_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "429",
            "resource_exhausted",
            "quota",
            "rate limit",
            "too many requests",
        )
    )


def _is_transient_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "500",
            "502",
            "503",
            "504",
            "unavailable",
            "overloaded",
            "timeout",
            "timed out",
            "deadline exceeded",
            "connection reset",
        )
    )


def _is_auth_or_model_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "api_key_invalid",
            "api key not valid",
            "invalid api key",
            "permission_denied",
            "not found",
            "404",
            "401",
        )
    )


def _compute_retry_delay(attempt: int, exc: Exception) -> Optional[float]:
    match = _RETRY_HINT_RE.search(str(exc))
    if match:
        hint = float(match.group(1))
        if hint > _MAX_RETRY_WAIT_SECONDS:
            return None
        return hint + 0.5
    base = min(2.0 * (2 ** attempt), 12.0)
    return base + random.uniform(0.0, 0.75)


class GeminiJSONClient:
    """Thin async Gemini wrapper with pacing, retries, and strict Pydantic parsing."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = asyncio.Lock()
        self._last_call_monotonic = 0.0
        self._llm: Optional[ChatGoogleGenerativeAI] = None

    def _get_llm(self) -> ChatGoogleGenerativeAI:
        if not self.settings.has_gemini_key:
            raise GeminiConfigError(
                "GEMINI_API_KEY is missing or still set to the placeholder in .env. "
                "Add a free Gemini API key from Google AI Studio and save .env."
            )
        if self._llm is None:
            self._llm = ChatGoogleGenerativeAI(
                model=self.settings.gemini_model,
                google_api_key=self.settings.gemini_api_key.strip(),
                temperature=0.2,
                timeout=self.settings.gemini_timeout_seconds,
                max_retries=0,  # We manage retries ourselves with pacing & clear errors
                response_mime_type="application/json",
            )
        return self._llm

    async def _pace(self) -> None:
        min_interval = max(0.0, self.settings.gemini_min_call_interval_seconds)
        if min_interval <= 0:
            return
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_call_monotonic
            if self._last_call_monotonic > 0 and elapsed < min_interval:
                await asyncio.sleep(min_interval - elapsed)
            self._last_call_monotonic = time.monotonic()

    async def invoke_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_cls: Type[T],
    ) -> T:
        """Call Gemini, retry on free-tier limit errors, and validate into schema_cls."""
        llm = self._get_llm()
        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt),
        ]

        max_retries = max(0, self.settings.gemini_max_retries)
        last_error: Optional[Exception] = None

        for attempt in range(max_retries + 1):
            await self._pace()
            try:
                response = await llm.ainvoke(messages)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if _is_auth_or_model_error(exc):
                    raise GeminiConfigError(
                        f"Gemini rejected the request for model '{self.settings.gemini_model}'. "
                        "Check GEMINI_API_KEY and GEMINI_MODEL in .env."
                    ) from exc

                if _is_rate_limit_error(exc):
                    delay = _compute_retry_delay(attempt, exc)
                    if delay is None or attempt >= max_retries:
                        raise GeminiRateLimitError(
                            f"Gemini free-tier rate limit reached for '{self.settings.gemini_model}'. "
                            "Please wait a minute and try again."
                        ) from exc
                    await asyncio.sleep(delay)
                    continue

                if _is_transient_error(exc) and attempt < max_retries:
                    delay = _compute_retry_delay(attempt, exc) or 2.0
                    await asyncio.sleep(delay)
                    continue

                raise GeminiClientError(
                    f"Gemini analysis failed ({type(exc).__name__}): {exc}",
                    status_code=502,
                ) from exc

            raw_text = _message_content_to_text(response.content)
            try:
                data = extract_json_object(raw_text)
                return schema_cls.model_validate(data)
            except (ValueError, ValidationError) as parse_exc:
                last_error = parse_exc
                if attempt >= max_retries:
                    raise GeminiClientError(
                        f"Gemini returned invalid structured JSON: {parse_exc}",
                        status_code=502,
                    ) from parse_exc
                # Retry once with a slightly stronger format reminder
                messages = [
                    SystemMessage(content=system_prompt),
                    HumanMessage(
                        content=(
                            f"{user_prompt}\n\n"
                            "IMPORTANT: Return ONLY a single valid JSON object matching the exact schema. "
                            "No prose, no markdown fences."
                        )
                    ),
                ]
                await asyncio.sleep(1.0)

        raise GeminiClientError(
            f"Gemini analysis failed after retries: {last_error}",
            status_code=502,
        )
