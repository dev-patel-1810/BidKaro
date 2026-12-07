"""Configurable AI provider used for structured requirement extraction.

Only JSON responses are requested, and callers must treat the result as
untrusted input: validate it with Pydantic and verify every citation against
the source page before storing it.
"""

from __future__ import annotations

import json
import time
from typing import Any, Protocol

import httpx

from app.core.settings import Settings, get_settings

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 3
#: A provider that answers "try again in 35s" is telling the truth, and a fixed
#: 3/6/9s backoff is why a batch used to fail while the limit was about to
#: reset. The wait is honoured but capped, so a background pass keeps moving
#: and a request thread is never held for a minute.
MAX_RETRY_WAIT_SECONDS = 30


def _retry_after_seconds(response: Any) -> float | None:
    """The provider's own wait, uncapped. ``None`` when it did not say."""

    try:
        header = str(response.headers.get("retry-after") or "").strip()
    except AttributeError:
        return None
    if not header:
        return None
    try:
        return max(float(header), 0.0)
    except ValueError:
        return None


def _retry_wait(response: Any, attempt: int) -> float:
    wait = float(3 * (attempt + 1))
    header = _retry_after_seconds(response)
    if header is not None:
        wait = max(wait, header)
    return min(wait, MAX_RETRY_WAIT_SECONDS)


class AIError(RuntimeError):
    """Any failure talking to the configured AI provider.

    ``retry_after`` is the provider's own instruction when it gave one. The
    background pass uses it to schedule its next attempt instead of guessing a
    fixed backoff that is either too short (and burns another refusal) or too
    long (and leaves the queue idle).
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def requests_made(provider: Any) -> int:
    """How many HTTP calls a provider has made, retries included."""

    return int(getattr(provider, "requests", 0) or 0)


class AINotConfigured(AIError):
    """Raised when the selected provider has no API key or model."""


class AIProvider(Protocol):
    model: str

    @property
    def configured(self) -> bool: ...

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]: ...


class GroqProvider:
    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        base_url: str = "https://api.groq.com/openai/v1",
        timeout_seconds: int = 60,
        max_output_tokens: int = 4000,
    ) -> None:
        self.api_key = api_key.strip()
        self.model = model.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_output_tokens = max_output_tokens
        #: Every HTTP attempt, including retries. The budget is counted from
        #: this, because the provider meters the request, not the batch.
        self.requests = 0

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.model and self.base_url)

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        if not self.configured:
            raise AINotConfigured("GROQ_API_KEY and GROQ_MODEL must be configured.")

        response = None
        for attempt in range(MAX_ATTEMPTS):
            body: dict[str, Any] = {
                "model": self.model,
                "temperature": 0,
                "max_tokens": self.max_output_tokens,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            }
            if "gpt-oss" in self.model.lower():
                body["reasoning_effort"] = "low"
            self.requests += 1
            try:
                response = httpx.post(
                    f"{self.base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=body,
                    timeout=self.timeout_seconds,
                )
            except httpx.HTTPError as exc:
                raise AIError(f"AI request failed ({type(exc).__name__}).") from exc

            if response.status_code not in RETRYABLE_STATUS or attempt == MAX_ATTEMPTS - 1:
                break
            time.sleep(_retry_wait(response, attempt))

        if response is None:
            raise AIError("AI request failed before a response was received.")
        if response.status_code >= 400:
            detail = ""
            try:
                payload = response.json()
                detail = str((payload.get("error") or {}).get("message") or "")[:300]
            except (ValueError, AttributeError):
                detail = ""
            raise AIError(
                f"AI provider returned HTTP {response.status_code}."
                + (f" {detail}" if detail else ""),
                status_code=response.status_code,
                retry_after=_retry_after_seconds(response),
            )
        try:
            content = response.json()["choices"][0]["message"]["content"]
            return json.loads(content)
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise AIError("AI provider returned an invalid JSON payload.") from exc


class GeminiProvider:
    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        timeout_seconds: int = 60,
        max_output_tokens: int = 4000,
    ) -> None:
        self.api_key = api_key.strip()
        self.model = model.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_output_tokens = max_output_tokens
        self.requests = 0

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.model and self.base_url)

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        if not self.configured:
            raise AINotConfigured("GEMINI_API_KEY and GEMINI_MODEL must be configured.")

        response = None
        for attempt in range(MAX_ATTEMPTS):
            self.requests += 1
            try:
                response = httpx.post(
                    f"{self.base_url}/models/{self.model}:generateContent",
                    params={"key": self.api_key},
                    json={
                        "systemInstruction": {"parts": [{"text": system}]},
                        "contents": [{"role": "user", "parts": [{"text": user}]}],
                        "generationConfig": {
                            "temperature": 0,
                            "maxOutputTokens": self.max_output_tokens,
                            "responseMimeType": "application/json",
                        },
                    },
                    timeout=self.timeout_seconds,
                )
            except httpx.HTTPError as exc:
                raise AIError(f"AI request failed ({type(exc).__name__}).") from exc

            if response.status_code not in RETRYABLE_STATUS or attempt == MAX_ATTEMPTS - 1:
                break
            time.sleep(_retry_wait(response, attempt))

        if response is None:
            raise AIError("AI request failed before a response was received.")
        if response.status_code >= 400:
            detail = ""
            try:
                payload = response.json()
                detail = str((payload.get("error") or {}).get("message") or "")[:300]
            except (ValueError, AttributeError):
                detail = ""
            raise AIError(
                f"AI provider returned HTTP {response.status_code}."
                + (f" {detail}" if detail else ""),
                status_code=response.status_code,
                retry_after=_retry_after_seconds(response),
            )
        try:
            content = response.json()["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(content)
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise AIError("AI provider returned an invalid JSON payload.") from exc


class UnconfiguredProvider:
    def __init__(self, reason: str) -> None:
        self.reason = reason
        self.model = ""
        self.requests = 0

    @property
    def configured(self) -> bool:
        return False

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        raise AINotConfigured(self.reason)


class RoutingProvider:
    """Use both models for what each is better at, with the other as fallback.

    The two providers fail differently, so neither is a spare tyre:

    * **Groq** (`openai/gpt-oss-120b`) answers in about a second. The judging
      work — hundreds of small, closed-label calls over tender titles — is
      latency-bound, so it goes here first.
    * **Gemini** (`gemini-3.6-flash`) carries a much larger context window and
      reasons better over a long mixed document. Prompts above
      ``large_context_chars`` (a full tender's requirement set, a digest built
      from many feedback lines) go here first.

    A failure is not wasted time: if the first provider returns a 429, a 503,
    a timeout or malformed JSON, the same prompt is retried on the other one
    before the call is reported as failed. That is what keeps a batch moving
    when one provider is rate-limited or "experiencing high demand", which
    happened on Gemini during development while Groq answered in a second.

    ``model`` names the policy, not one model, because a single judgement can
    be written by either provider. The stored provenance is honest about that.
    """

    def __init__(
        self,
        fast: AIProvider,
        long_context: AIProvider,
        *,
        large_context_chars: int = 24000,
    ) -> None:
        self.fast = fast
        self.long_context = long_context
        self.large_context_chars = max(0, large_context_chars)
        self.last_model = ""

    @property
    def requests(self) -> int:
        return requests_made(self.fast) + requests_made(self.long_context)

    @property
    def configured(self) -> bool:
        return bool(self.fast.configured or self.long_context.configured)

    @property
    def model(self) -> str:
        parts = []
        if self.fast.configured:
            parts.append(f"groq:{self.fast.model}")
        if self.long_context.configured:
            parts.append(f"gemini:{self.long_context.model}")
        return "auto(" + "|".join(parts) + ")"

    def _order(self, size: int) -> list[AIProvider]:
        if size >= self.large_context_chars:
            preferred = [self.long_context, self.fast]
        else:
            preferred = [self.fast, self.long_context]
        return [provider for provider in preferred if provider.configured]

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        size = len(system) + len(user)
        providers = self._order(size)
        if not providers:
            raise AINotConfigured(
                "No AI provider is configured. Set GROQ_API_KEY or GEMINI_API_KEY."
            )
        errors: list[str] = []
        retry_after: float | None = None
        for provider in providers:
            try:
                result = provider.complete_json(system=system, user=user)
            except AINotConfigured as exc:
                errors.append(str(exc))
                continue
            except AIError as exc:
                # A refused or failed call is exactly when the other model is
                # worth trying; both failing is reported below.
                errors.append(f"{provider.model}: {exc}")
                if exc.retry_after is not None:
                    retry_after = max(retry_after or 0.0, exc.retry_after)
                continue
            self.last_model = provider.model
            return result
        raise AIError(
            "Every configured AI provider failed. " + " | ".join(errors),
            retry_after=retry_after,
        )


def build_ai_provider(settings: Settings | None = None) -> AIProvider:
    current = settings or get_settings()
    provider = (current.ai_provider or "").strip().lower()

    def groq() -> AIProvider:
        return GroqProvider(
            current.groq_api_key,
            current.groq_model,
            base_url=current.groq_base_url,
            timeout_seconds=current.ai_request_timeout_seconds,
            max_output_tokens=current.ai_max_output_tokens,
        )

    def gemini() -> AIProvider:
        return GeminiProvider(
            current.gemini_api_key,
            current.gemini_model,
            base_url=current.gemini_base_url,
            timeout_seconds=current.ai_request_timeout_seconds,
            max_output_tokens=current.ai_max_output_tokens,
        )

    if provider in ("auto", "both", "router"):
        return RoutingProvider(
            groq(),
            gemini(),
            large_context_chars=current.ai_large_context_chars,
        )
    if provider == "gemini":
        return gemini()
    if provider == "groq":
        return groq()
    return UnconfiguredProvider(
        f"Unsupported AI_PROVIDER '{current.ai_provider}'. "
        "Use 'auto', 'groq' or 'gemini'."
    )
