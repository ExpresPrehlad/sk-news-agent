"""
Gemini klient (Google AI Studio, free tier).

Voláme REST endpoint priamo cez requests — bez google SDK, nech držíme
závislosti minimálne. Free tier limity (RPM/RPD) sa prejavia ako HTTP 429;
klasifikáciu chýb rieši router, my tu len prekladáme HTTP na výnimky.
"""

from __future__ import annotations

import logging
import math

import requests

from . import diagnostics

from ..config import GEMINI_API_KEY, LLM_TIMEOUT

log = logging.getLogger(__name__)

_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_FREE_MODELS = frozenset({
    "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
    "gemini-3.5-flash", "gemini-3.8-flash",
})


class LLMError(Exception):
    """Základná chyba LLM volania."""

    def __init__(self, message: str, retryable_next: bool = True, *, code: str = "llm_error"):
        super().__init__(message)
        # retryable_next=True → router má skúsiť ďalší model v reťazi.
        self.retryable_next = retryable_next
        self.code = diagnostics.safe_code(code)


class RateLimited(LLMError):
    """Quota/backpressure, optionally shared across all provider models."""

    def __init__(self, message: str, *, provider_wide: bool = False,
                 cooldown_seconds: float = 60.0, code: str = "rate_limit"):
        super().__init__(message, code=code)
        self.provider_wide = provider_wide
        self.cooldown_seconds = max(1.0, min(86400.0, cooldown_seconds)) \
            if math.isfinite(cooldown_seconds) else 60.0


def _rate_error(resp, model: str) -> RateLimited:
    seconds = 60.0
    daily = False
    dimensions = set()
    try:
        seconds = max(seconds, float(resp.headers.get("Retry-After", "0")))
    except (TypeError, ValueError):
        pass
    try:
        for detail in resp.json().get("error", {}).get("details", []):
            delay = detail.get("retryDelay")
            if isinstance(delay, str) and delay.endswith("s"):
                seconds = max(seconds, float(delay[:-1]))
            for violation in detail.get("violations", []):
                quota = str(violation.get("quotaId", "")).lower().replace("_", "")
                daily = daily or "perday" in quota
                if "perday" in quota and "request" in quota:
                    dimensions.add("requests_per_day")
                elif "perminute" in quota and "token" in quota:
                    dimensions.add("tokens_per_minute")
                elif "perminute" in quota and "request" in quota:
                    dimensions.add("requests_per_minute")
                else:
                    dimensions.add("other")
    except (ValueError, TypeError, AttributeError):
        pass
    diagnostics.note_gemini_metadata(quota_dimensions=dimensions)
    return RateLimited(
        f"Gemini {model}: {'daily quota' if daily else 'rate limit'} (429)",
        cooldown_seconds=86400.0 if daily else seconds,
        code="daily_quota" if daily else "rate_limit",
    )


def generate(
    model: str, system: str, user: str, max_tokens: int = 2048, *,
    response_schema: dict | None = None, timeout: float | None = None,
) -> str:
    if model not in _FREE_MODELS:
        raise LLMError("Gemini: model nie je v overenom free-tier zozname", code="model_not_allowed")
    if not GEMINI_API_KEY:
        raise LLMError("GEMINI_API_KEY nie je nastavený", retryable_next=False, code="missing_api_key")

    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {
            "temperature": 0.3,
            # Thinking shares the output budget. Keep room for JSON without
            # adding requests, tools, grounding or a paid service tier.
            "maxOutputTokens": max_tokens + 2048,
            "thinkingConfig": {"thinkingLevel": "LOW", "includeThoughts": False},
        },
    }
    if response_schema is not None:
        payload["generationConfig"].update({
            "responseMimeType": "application/json",
            "responseJsonSchema": response_schema,
        })
    try:
        diagnostics.note_request()
        resp = requests.post(
            _ENDPOINT.format(model=model),
            headers={"x-goog-api-key": GEMINI_API_KEY},
            json=payload,
            timeout=LLM_TIMEOUT if timeout is None else timeout,
        )
    except requests.RequestException as exc:
        # Request exceptions can contain a URL/API key. Do not log their text.
        raise LLMError(f"Gemini sieťová chyba ({type(exc).__name__})",
                       code="request_timeout" if isinstance(exc, requests.Timeout)
                       else "network_error") from exc

    diagnostics.note_response(status=resp.status_code)
    if resp.status_code != 200:
        try:
            error = resp.json().get("error", {})
            diagnostics.note_gemini_metadata(error_status=error.get("status"))
        except (ValueError, TypeError, AttributeError):
            pass
    if resp.status_code == 429:
        raise _rate_error(resp, model)
    if resp.status_code != 200:
        raise LLMError(f"Gemini {model}: HTTP {resp.status_code}",
                       retryable_next=resp.status_code != 401, code="http_error")

    try:
        data = resp.json()
        diagnostics.note_gemini_metadata(model_version=data.get("modelVersion"))
        candidate = data["candidates"][0]
        finish = candidate.get("finishReason")
        usage = data.get("usageMetadata")
        usage = usage if isinstance(usage, dict) else {}
        diagnostics.note_response(
            status=200, input_tokens=usage.get("promptTokenCount"),
            output_tokens=usage.get("candidatesTokenCount"),
            reasoning_tokens=usage.get("thoughtsTokenCount"), finish=finish,
        )
        if finish not in (None, "STOP"):
            raise LLMError(f"Gemini {model}: nedokončený/blokovaný výstup",
                           code="incomplete_output")
        parts = candidate["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        log.info("LLM usage model=gemini/%s input=%s output=%s thoughts=%s",
                 model, diagnostics.token_count(usage.get("promptTokenCount")),
                 diagnostics.token_count(usage.get("candidatesTokenCount")),
                 diagnostics.token_count(usage.get("thoughtsTokenCount")))
    except (KeyError, IndexError, ValueError, TypeError, AttributeError) as exc:
        raise LLMError(f"Gemini {model}: nečakaný formát odpovede", code="unexpected_response") from exc

    if not text:
        raise LLMError(f"Gemini {model}: prázdna odpoveď (safety block?)", code="empty_response")
    return text
