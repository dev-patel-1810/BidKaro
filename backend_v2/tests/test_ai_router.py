"""The AI router: right model first, the other one when it fails.

Neither provider is a spare tyre. Groq answers in about a second, which is what
hundreds of closed-label judgments need; Gemini carries a much larger context,
which is what a whole tender or a feedback digest needs. The point of these
tests is that routing is decided by the prompt, and a refused call is retried
on the other provider instead of failing the batch.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.ai import (
    AIError,
    AINotConfigured,
    MAX_RETRY_WAIT_SECONDS,
    RoutingProvider,
    _retry_wait,
)


class FakeProvider:
    def __init__(self, name: str, *, fail: bool = False, configured: bool = True):
        self.model = name
        self.fail = fail
        self.calls = 0
        self._configured = configured

    @property
    def configured(self) -> bool:
        return self._configured

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        self.calls += 1
        if self.fail:
            raise AIError(f"{self.model} is unavailable.", status_code=503)
        return {"by": self.model, "chars": len(system) + len(user)}


def test_a_small_prompt_goes_to_the_fast_model():
    fast = FakeProvider("groq")
    long = FakeProvider("gemini")
    router = RoutingProvider(fast, long, large_context_chars=100)

    result = router.complete_json(system="a", user="b")

    assert result["by"] == "groq"
    assert (fast.calls, long.calls) == (1, 0)
    assert router.last_model == "groq"


def test_a_large_prompt_goes_to_the_long_context_model():
    fast = FakeProvider("groq")
    long = FakeProvider("gemini")
    router = RoutingProvider(fast, long, large_context_chars=100)

    result = router.complete_json(system="x" * 60, user="y" * 60)

    assert result["by"] == "gemini"
    assert (fast.calls, long.calls) == (0, 1)


def test_a_failed_fast_call_falls_back_instead_of_failing_the_batch():
    fast = FakeProvider("groq", fail=True)
    long = FakeProvider("gemini")
    router = RoutingProvider(fast, long, large_context_chars=100)

    result = router.complete_json(system="a", user="b")

    assert result["by"] == "gemini"
    assert fast.calls == 1 and long.calls == 1


def test_a_failed_long_call_falls_back_to_the_fast_one():
    fast = FakeProvider("groq")
    long = FakeProvider("gemini", fail=True)
    router = RoutingProvider(fast, long, large_context_chars=100)

    result = router.complete_json(system="x" * 60, user="y" * 60)

    assert result["by"] == "groq"


def test_an_unconfigured_provider_is_skipped_without_a_call():
    fast = FakeProvider("groq", configured=False)
    long = FakeProvider("gemini")
    router = RoutingProvider(fast, long, large_context_chars=100)

    result = router.complete_json(system="a", user="b")

    assert result["by"] == "gemini"
    assert fast.calls == 0


def test_both_failing_is_one_clear_error():
    router = RoutingProvider(
        FakeProvider("groq", fail=True),
        FakeProvider("gemini", fail=True),
        large_context_chars=100,
    )

    with pytest.raises(AIError) as caught:
        router.complete_json(system="a", user="b")

    message = str(caught.value)
    assert "groq" in message and "gemini" in message


def test_no_configured_provider_says_what_to_set():
    router = RoutingProvider(
        FakeProvider("groq", configured=False),
        FakeProvider("gemini", configured=False),
    )

    assert router.configured is False
    with pytest.raises(AINotConfigured) as caught:
        router.complete_json(system="a", user="b")
    assert "GROQ_API_KEY" in str(caught.value)


def test_the_model_name_names_the_policy_not_one_model():
    router = RoutingProvider(FakeProvider("groq-x"), FakeProvider("gemini-y"))

    assert router.model == "auto(groq:groq-x|gemini:gemini-y)"

def test_a_rate_limit_answer_is_waited_out_using_its_own_retry_after():
    class Response:
        headers = {"retry-after": "12"}

    assert _retry_wait(Response(), 0) == 12


def test_a_retry_after_longer_than_the_cap_is_clamped():
    class Response:
        headers = {"retry-after": "600"}

    assert _retry_wait(Response(), 0) == MAX_RETRY_WAIT_SECONDS


def test_a_missing_or_odd_retry_after_falls_back_to_backoff():
    class Missing:
        headers = {}

    class Odd:
        headers = {"retry-after": "soon"}

    assert _retry_wait(Missing(), 1) == 6
    assert _retry_wait(Odd(), 1) == 6
