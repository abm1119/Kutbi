import pytest

from backend.models import ApplicationGuide
from backend.services.openrouter_service import OpenRouterService, TokenUsage
from backend.services.youtube_service import YouTubeAuthenticationError, YouTubeService
from backend.utils.transcript_chunker import TranscriptChunker


class DummyResponse:
    def __init__(self, payload=None, status_code=200):
        self._payload = payload or {}
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


def test_openrouter_retries_then_raises(monkeypatch):
    service = OpenRouterService.__new__(OpenRouterService)
    service.api_key = "test"
    service.model = "test-model"
    service.base_url = "https://example.test"
    service.chunker = TranscriptChunker(max_tokens=1000)
    service.max_retries = 2
    service.retry_delay = 0

    calls = {"count": 0}

    def fake_post(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] < 2:
            raise RuntimeError("temporary failure")
        return DummyResponse({
            "choices": [{"message": {"content": '{"big_idea": "ok"}'}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    monkeypatch.setattr("backend.services.openrouter_service.requests.post", fake_post)

    content, usage = service._chat_completion(
        [{"role": "user", "content": "hello"}], 0.1, 16
    )

    assert content == '{"big_idea": "ok"}'
    assert usage.total_tokens == 2
    assert calls["count"] == 2


def test_openrouter_reports_empty_provider_content_with_finish_reason(monkeypatch):
    service = OpenRouterService.__new__(OpenRouterService)
    service.api_key = "test"
    service.model = "test-model"
    service.base_url = "https://example.test"
    service.chunker = TranscriptChunker(max_tokens=1000)
    service.max_retries = 1
    service.retry_delay = 0

    monkeypatch.setattr(
        "backend.services.openrouter_service.requests.post",
        lambda *args, **kwargs: DummyResponse({
            "choices": [{
                "message": {"content": None},
                "finish_reason": "length",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 0},
        }),
    )

    with pytest.raises(ValueError, match="finish_reason=length"):
        service._chat_completion([{"role": "user", "content": "hello"}], 0.1, 16)


def test_openrouter_retries_empty_generation_instead_of_returning_placeholder():
    service = OpenRouterService.__new__(OpenRouterService)
    service.max_retries = 2
    service.retry_delay = 0
    calls = {"count": 0}
    valid_guide = (
        '{"big_idea":"A useful insight","key_terms":["Ontology - a formal model"],'
        '"apply_5min":["Write down key concepts"],'
        '"implementation_steps":["Map the concepts"]}'
    )

    def fake_completion(*args, **kwargs):
        calls["count"] += 1
        content = "" if calls["count"] == 1 else valid_guide
        return content, TokenUsage(total_tokens=5)

    service._chat_completion = fake_completion

    result = service._synthesize_single("transcript", {"title": "test video"})

    assert calls["count"] == 2
    assert result.guide.big_idea == "A useful insight"


def test_openrouter_increases_token_limit_after_empty_length_response(monkeypatch):
    service = OpenRouterService.__new__(OpenRouterService)
    service.api_key = "test"
    service.model = "test-model"
    service.base_url = "https://example.test"
    service.chunker = TranscriptChunker(max_tokens=1000)
    service.max_retries = 2
    service.retry_delay = 0
    monkeypatch.setattr(
        "backend.services.openrouter_service.settings.response_max_tokens", 1024
    )

    valid_guide = (
        '{"big_idea":"A useful insight","key_terms":["Ontology - a formal model"],'
        '"apply_5min":["Write down key concepts"],'
        '"implementation_steps":["Map the concepts"]}'
    )
    max_tokens_requested = []
    responses = [
        DummyResponse({
            "choices": [{
                "message": {"content": None},
                "finish_reason": "length",
            }],
        }),
        DummyResponse({
            "choices": [{"message": {"content": valid_guide}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }),
    ]

    def fake_post(*args, **kwargs):
        max_tokens_requested.append(kwargs["json"]["max_tokens"])
        return responses.pop(0)

    monkeypatch.setattr("backend.services.openrouter_service.requests.post", fake_post)

    result = service._synthesize_single("transcript", {"title": "test video"})

    assert result.guide.big_idea == "A useful insight"
    assert max_tokens_requested == [1024, 2048]


def test_parse_response_rejects_truncated_json():
    service = OpenRouterService.__new__(OpenRouterService)

    with pytest.raises(ValueError, match="not complete valid JSON"):
        service._parse_response('{"big_idea":"Truncated')


def test_merge_failure_does_not_return_a_partial_guide():
    service = OpenRouterService.__new__(OpenRouterService)
    service.max_retries = 2
    service.retry_delay = 0
    partial_guide = ApplicationGuide(
        big_idea="Only the first chunk",
        key_terms=["Term"],
        apply_5min=["Action"],
        implementation_steps=["Step"],
    )

    def fail_completion(*args, **kwargs):
        return "", TokenUsage()

    service._chat_completion = fail_completion

    with pytest.raises(RuntimeError, match="Failed to merge guide chunks"):
        service._merge_guides([partial_guide, partial_guide], {"title": "test video"})


def test_youtube_rate_limit_error_is_wrapped(monkeypatch):
    service = YouTubeService()

    class FakeTooManyRequests(Exception):
        pass

    monkeypatch.setattr(
        "backend.services.youtube_service.opentube.TooManyRequests", FakeTooManyRequests
    )

    with pytest.raises(YouTubeAuthenticationError):
        service._raise_if_rate_limited(FakeTooManyRequests("too many requests"))
