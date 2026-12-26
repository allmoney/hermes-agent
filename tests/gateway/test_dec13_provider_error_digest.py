"""dec13: raw provider envelopes must never reach chat verbatim.

Live leak (2026-12-13): a pool cascade produced

    Provider error:

    HTTP 502: data: {"error": {"message": "All keys exhausted. Last error:
    HTTP 400: ... (request id: 2026...) ...

    🏁tokenrouter.com · 📅2026-01 · ~

and the gateway forwarded it to Telegram byte-for-byte. Two causes:
  * the 400-char/4-newline cap in ``_looks_like_gateway_provider_error``
    classified the long envelope as "not a provider error";
  * the default branch of ``_gateway_provider_error_reply`` forwarded the raw
    body (jul05 behaviour, meant for short actionable billing errors).

``_gateway_provider_error_digest`` extracts the cause and strips JSON,
request ids, URLs and the provider footer.
"""

# DEC13_PROVIDER_ERROR_DIGEST
# is_degenerate_model_output

from __future__ import annotations

import json

import pytest

from gateway.run import (
    _gateway_provider_error_digest,
    _gateway_provider_error_reply,
    _looks_like_gateway_provider_error,
    _sanitize_gateway_final_response,
)

LONG_CASCADE = (
    "Provider error:\n\n"
    'HTTP 502: data: {"error": {"message": "All keys exhausted. Last error: '
    'HTTP 400: {\\"error\\":{\\"message\\":\\"This prompt is longer than the free '
    "tier allows for a single request. Shorten it, or add credits: "
    'https://www.orcarouter.ai/console/billing (request id: 202612130944153306612108268d9d666L04RR3)'
    '\\"}}}"}}\n\n'
    "🏁tokenrouter.com · 📅2026-01 · ~"
)

SHORT_CASCADE = (
    "API call failed after 5 retries: HTTP 502: data: {\"error\": "
    "{\"message\": \"No enabled LLM keys pass admission thresholds \""
    "(18 skipped by CI/GDPval filter)\"}}"
)


class TestProviderErrorShape:
    def test_long_pool_cascade_is_recognised(self):
        """The 400-char cap must not whitelist a long provider envelope."""
        assert _looks_like_gateway_provider_error(LONG_CASCADE)

    def test_retry_cascade_without_provider_prefix_is_recognised(self):
        assert _looks_like_gateway_provider_error(SHORT_CASCADE)

    def test_normal_prose_with_http_code_is_not_flagged(self):
        # The documented rule: a marker buried in prose is content, not an
        # envelope. (A message that *starts* with "HTTP 404" is still treated
        # as an envelope by design — chat gets the sanitized short form.)
        text = (
            "Вчера разбирали, почему HTTP 404 means 'not found'. В этом проекте "
            "шлюз повторяет запрос и уходит в пул — подробности ниже, по ключу."
        )
        assert not _looks_like_gateway_provider_error(text)


class TestProviderErrorDigest:
    def test_digest_unwraps_json_and_drops_noise(self):
        digest = _gateway_provider_error_digest(LONG_CASCADE)
        assert "All keys exhausted" in digest
        assert "data:" not in digest
        assert "request id" not in digest.lower()
        assert "orcarouter" not in digest
        assert "🏁" not in digest
        assert len(digest) <= 181

    def test_digest_keeps_plain_short_message(self):
        digest = _gateway_provider_error_digest("HTTP 503: engine is not available temporarily")
        assert "engine is not available" in digest


class TestProviderErrorReply:
    def test_default_branch_does_not_forward_raw_body(self):
        reply = _gateway_provider_error_reply(LONG_CASCADE)
        assert "data:" not in reply
        assert "🏁" not in reply
        assert "request id" not in reply.lower()
        assert "Подробности — в логах шлюза" in reply
        assert "All keys exhausted" in reply

    def test_rate_limit_with_actionable_detail_without_json_keeps_hint(self):
        text = (
            "HTTP 429: Weekly usage limit reached. Resets in 3 days. "
            "Enable usage from your available balance: https://opencode.ai/workspace/x"
        )
        reply = _gateway_provider_error_reply(text)
        assert "rate limit" in reply.lower()
        assert "Resets in 3 days" in reply

    def test_telegram_sanitizer_end_to_end(self):
        out = _sanitize_gateway_final_response("telegram", LONG_CASCADE)
        assert "data:" not in out
        assert "🏁" not in out
        assert "Все ключи" in out or "All keys exhausted" in out

    def test_local_surface_keeps_raw_text(self):
        out = _sanitize_gateway_final_response("local", LONG_CASCADE)
        assert out == LONG_CASCADE


class TestDegenerateOutputGuard:
    GARBAGE = ("Сейчас позвольте подсказку:不清楚 `todo` читается как `[tool]`. "
               + "(Fact.) " * 421)

    def test_repeated_service_token_is_suppressed(self):
        out = _sanitize_gateway_final_response("telegram", self.GARBAGE)
        assert "нечитаемый ответ" in out
        assert "(Fact.)" not in out

    def test_long_normal_answer_is_delivered(self):
        normal = (
            "Разобрал очередь: девять элементов висели из-за гварда "
            "duplicate_answers_retry_storm. Причина — повторная вставка промпта. "
        ) * 12
        out = _sanitize_gateway_final_response("telegram", normal)
        assert out == normal
