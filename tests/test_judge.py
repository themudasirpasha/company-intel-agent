import json

from app.judge import judge_company


def _ok_signal(source: str, text: str) -> dict:
    return {
        "source": source,
        "status": "ok",
        "text": text,
        "data": None,
        "error": None,
        "duration_ms": 10,
    }


def _failed_signal(source: str, error: str = "failed") -> dict:
    return {
        "source": source,
        "status": "failed",
        "text": "",
        "data": None,
        "error": error,
        "duration_ms": 10,
    }


def test_valid_verdict_maps_google_news_source() -> None:
    signals = [
        _ok_signal("website", "B2B logistics platform automating freight workflows."),
        _ok_signal("google_news", "- Acme raises $40M Series B to expand operations team"),
        _ok_signal("wikipedia", "Acme is a B2B supply-chain automation company."),
    ]
    payload = {
        "fit": "yes",
        "confidence": 0.86,
        "evidence": [
            {"claim": "Automates B2B freight workflows.", "source": "website"},
            {"claim": "Raised $40M Series B and expanding operations.", "source": "news"},
            {"claim": "Described as supply-chain automation vendor.", "source": "wikipedia"},
        ],
        "follow_up_question": "Which manual freight workflows are highest priority to automate?",
    }

    result = judge_company(
        "Acme",
        "acme.com",
        signals,
        generate_fn=lambda _prompt: json.dumps(payload),
    )

    assert result.status == "ok"
    assert result.signals_succeeded == 3
    assert result.verdict is not None
    assert result.verdict.fit == "yes"
    assert result.verdict.confidence == 0.86
    assert [e.source for e in result.verdict.evidence] == ["website", "news", "wikipedia"]


def test_hallucinated_source_is_dropped() -> None:
    signals = [
        _ok_signal("website", "B2B freight operations software."),
        _ok_signal("google_news", "- Acme hiring operations engineers"),
        _failed_signal("wikipedia", "404"),
    ]
    payload = {
        "fit": "yes",
        "confidence": 0.8,
        "evidence": [
            {"claim": "B2B freight operations software.", "source": "website"},
            {"claim": "Hiring operations engineers.", "source": "news"},
            {"claim": "Founded in 2010 according to wiki.", "source": "wikipedia"},
        ],
        "follow_up_question": "How large is the operations team?",
    }

    result = judge_company(
        "Acme",
        "acme.com",
        signals,
        generate_fn=lambda _prompt: json.dumps(payload),
    )

    assert result.status == "ok"
    assert result.verdict is not None
    assert [e.source for e in result.verdict.evidence] == ["website", "news"]


def test_confidence_capped_when_fewer_than_two_signals_succeeded() -> None:
    signals = [
        _ok_signal("website", "B2B workflow automation for enterprise ops."),
        _failed_signal("google_news", "no relevant headlines"),
        _failed_signal("wikipedia", "No relevant Wikipedia page found"),
    ]
    payload = {
        "fit": "yes",
        "confidence": 0.92,
        "evidence": [
            {"claim": "Enterprise ops workflow automation.", "source": "website"},
        ],
        "follow_up_question": "Are there recent hiring or funding signals?",
    }

    result = judge_company(
        "Acme",
        "acme.com",
        signals,
        generate_fn=lambda _prompt: json.dumps(payload),
    )

    assert result.status == "ok"
    assert result.signals_succeeded == 1
    assert result.verdict is not None
    assert result.verdict.confidence == 0.4


def test_no_signals_shortcut_does_not_call_model() -> None:
    called = {"count": 0}

    def should_not_be_called(_prompt: str) -> str:
        called["count"] += 1
        raise AssertionError("Model should not be called when zero signals succeeded")

    signals = [
        _failed_signal("website", "timeout"),
        _failed_signal("google_news", "no relevant headlines"),
        _failed_signal("wikipedia", "not found"),
    ]

    result = judge_company(
        "Mystery Co",
        "mystery.example",
        signals,
        generate_fn=should_not_be_called,
    )

    assert called["count"] == 0
    assert result.status == "ok"
    assert result.signals_succeeded == 0
    assert result.verdict is not None
    assert result.verdict.fit == "maybe"
    assert result.verdict.confidence == 0.1
    assert result.verdict.evidence == []
    assert "more information" in result.verdict.follow_up_question.lower() or (
        "provide" in result.verdict.follow_up_question.lower()
    )


def test_invalid_json_retries_and_succeeds() -> None:
    attempts = {"count": 0}
    sleeps: list[float] = []
    valid = json.dumps(
        {
            "fit": "maybe",
            "confidence": 0.55,
            "evidence": [
                {"claim": "Operates B2B billing portal.", "source": "website"},
                {"claim": "Launched new enterprise tier.", "source": "news"},
            ],
            "follow_up_question": "What volume of manual ops tickets do they process?",
        }
    )

    def flaky_model(_prompt: str) -> str:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return "{not valid json"
        return valid

    signals = [
        _ok_signal("website", "B2B billing portal."),
        _ok_signal("google_news", "- Acme launches new enterprise tier"),
    ]

    result = judge_company(
        "Acme",
        "acme.com",
        signals,
        retries=2,
        backoff_seconds=0.25,
        generate_fn=flaky_model,
        sleep_fn=sleeps.append,
    )

    assert result.status == "ok"
    assert attempts["count"] == 2
    assert sleeps == [0.25]
    assert result.verdict is not None
    assert result.verdict.fit == "maybe"


def test_rate_limit_429_retries_then_returns_failed_without_raising() -> None:
    attempts = {"count": 0}
    sleeps: list[float] = []

    class FakeRateLimitError(Exception):
        code = 429

    def rate_limited_model(_prompt: str) -> str:
        attempts["count"] += 1
        raise FakeRateLimitError("429 RESOURCE_EXHAUSTED: rate limit exceeded")

    signals = [
        _ok_signal("website", "B2B logistics platform."),
        _ok_signal("google_news", "- Acme announces expansion"),
    ]

    result = judge_company(
        "Acme",
        "acme.com",
        signals,
        retries=2,
        backoff_seconds=0.5,
        generate_fn=rate_limited_model,
        sleep_fn=sleeps.append,
    )

    assert result.status == "failed"
    assert result.verdict is None
    assert attempts["count"] == 3
    assert sleeps == [0.5, 1.0]
    assert "429" in (result.error or "")
