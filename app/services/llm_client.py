"""Provider-agnostic LiteLLM client with ordered model failover and mock support."""

from __future__ import annotations

import asyncio
import atexit
import inspect
import json
import logging
import re
import threading
import time
import types
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import (
    Annotated,
    Any,
    Callable,
    Literal,
    Optional,
    Type,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

import litellm


_PERCENT_MATCH_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:%|percent\b|pct\b|प्रतिशत|टक्के)",
    re.IGNORECASE,
)
_EXPLICIT_DISCOUNT_KV_RE = re.compile(
    r"discount(?:_pct)?\s*[:=]\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_NON_DISCOUNT_PCT_CUE_RE = re.compile(
    r"(?:\b(?:advance|adv|deposit|upfront|gst|cgst|sgst|igst|tax|vat|balance|down\s*payment|booking|token|partial|payment|paid|installment|emi|interest|commission)\b|अग्रिम|एडवांस|जीएसटी|टैक्स|आगाऊ)",
    re.IGNORECASE,
)
_DISCOUNT_WORD_CUE_RE = re.compile(
    r"(?:\b(?:discounts?|off|less|concession|bargain|rebate|waive|waiver|cheaper|lower\s+price|best\s+price|reduce\s+price|negotiate|special\s+rate|better\s+rate|chhut|savalat|savlat|kam|kami)\b|डिस्काउंट|छूट|कम|सवलत|कमी|भाव कमी)",
    re.IGNORECASE,
)


def extract_discount_pct_from_text(text: str) -> Optional[float]:
    """Extract a discount percentage only when tied to a discount cue, excluding advance/deposit/GST/payment %."""
    raw = (text or "").strip()
    if not raw:
        return None
    kv_match = _EXPLICIT_DISCOUNT_KV_RE.search(raw)
    if kv_match:
        return float(kv_match.group(1))

    for match in _PERCENT_MATCH_RE.finditer(raw):
        start, end = match.span()
        before = raw[max(0, start - 24) : start]
        raw_after = raw[end : min(len(raw), end + 28)]
        # Stop trailing window at clause break, conjunction, or next percentage
        after = re.split(
            r"[,;.]|\b(?:with|and|on|for|plus|after|before)\b|\d+\s*%",
            raw_after,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        # Exclude percentages attached to advance, deposit, upfront, GST, tax, balance, etc.
        if _NON_DISCOUNT_PCT_CUE_RE.search(after):
            continue
        if _NON_DISCOUNT_PCT_CUE_RE.search(before[-18:]) and not _DISCOUNT_WORD_CUE_RE.search(after[:16]):
            continue
        # Require a genuine discount cue near the percentage (prevents bare "50%?" from becoming a discount)
        if _DISCOUNT_WORD_CUE_RE.search(before) or _DISCOUNT_WORD_CUE_RE.search(after):
            return float(match.group(1))
        # Also allow message-level discount cue if this % has no non-discount cue anywhere adjacent
        if _DISCOUNT_WORD_CUE_RE.search(raw) and not _NON_DISCOUNT_PCT_CUE_RE.search(before + " " + after):
            return float(match.group(1))
    return None


def _cleanup_litellm_clients() -> None:
    """Close LiteLLM module-level HTTP/AsyncHTTP clients before Python shutdown."""
    client = getattr(litellm, "module_level_client", None)
    if client is not None and callable(getattr(client, "close", None)):
        try:
            client.close()
        except Exception:
            pass

    aclient = getattr(litellm, "module_level_aclient", None)
    if aclient is not None and callable(getattr(aclient, "close", None)):
        try:
            if inspect.iscoroutinefunction(aclient.close):
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(aclient.close())
            else:
                result = aclient.close()
                if inspect.isawaitable(result):
                    try:
                        asyncio.get_running_loop()
                    except RuntimeError:
                        asyncio.run(result)
                    else:
                        if hasattr(result, "close"):
                            result.close()
        except Exception:
            pass


atexit.register(_cleanup_litellm_clients)

from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticUndefined

from app.core.config import Settings, get_settings
from app.services.language_service import detect_language_and_script
from app.models.schemas import (
    ConversationSummary,
    Intent,
    LeadStage,
    Priority,
    QualificationResult,
)

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_CODE_FENCE_RE = re.compile(
    r"^\s*```(?:json|JSON)?\s*\n?(.*?)\n?\s*```\s*$",
    re.DOTALL,
)

_AUTH_STATUS_CODES = frozenset({401, 403})
_AUTH_CLASS_NAMES = frozenset(
    {"AuthenticationError", "InvalidAPIKey", "PermissionDeniedError"}
)
_NOT_FOUND_STATUS_CODES = frozenset({404})
_NOT_FOUND_CLASS_NAMES = frozenset({"NotFoundError"})
_AUTH_TEXT_MARKERS = (
    "401",
    "403",
    "authenticationerror",
    "invalid api key",
    "invalid_api_key",
    "api key not valid",
    "incorrect api key",
    "unauthorized",
    "forbidden",
)


class _JsonValidationExhaustedError(ValueError):
    """Internal marker indicating JSON schema validation failed after repair retry."""


_UNSUPPORTED_PARAM_MARKERS = (
    "unsupported",
    "unknown parameter",
    "unknown argument",
    "unrecognized",
    "not supported",
    "extra_forbidden",
    "invalid parameter",
    "unexpected keyword",
    "additional properties",
)


def _is_unsupported_kwarg_error(exc: Exception, kwarg_name: str) -> bool:
    """Return True if a provider rejected ``kwarg_name`` as unsupported/unknown."""
    msg_lower = str(exc).lower()
    if kwarg_name.lower() not in msg_lower:
        return False
    for cls in type(exc).__mro__:
        if cls.__name__ == "UnsupportedParamsError":
            return True
    if any(marker in msg_lower for marker in _UNSUPPORTED_PARAM_MARKERS):
        return True
    status_code = getattr(exc, "status_code", None)
    return status_code == 400 and "param" in msg_lower


def _detect_provider(model: str) -> str:
    """Map a LiteLLM model identifier to its provider key-pool name."""
    lower = (model or "").strip().lower()
    if lower.startswith(("gemini/", "google/")):
        return "gemini"
    if lower.startswith("groq/"):
        return "groq"
    if lower.startswith(("openai/", "gpt-")):
        return "openai"
    return "other"


def _is_auth_error(exc: Exception) -> bool:
    """Return True for authentication/authorization failures that should rotate immediately."""
    status_code = getattr(exc, "status_code", None)
    if status_code in _AUTH_STATUS_CODES:
        return True
    for cls in type(exc).__mro__:
        if cls.__name__ in _AUTH_CLASS_NAMES:
            return True
    msg_lower = str(exc).lower()
    return any(marker in msg_lower for marker in _AUTH_TEXT_MARKERS)


def _is_model_not_found_error(exc: Exception) -> bool:
    """Return True when a provider reports the model itself is missing/deprecated (404)."""
    status_code = getattr(exc, "status_code", None)
    if status_code in _NOT_FOUND_STATUS_CODES:
        return True
    for cls in type(exc).__mro__:
        if cls.__name__ in _NOT_FOUND_CLASS_NAMES:
            return True
    msg_lower = str(exc).lower()
    return (
        "no longer available" in msg_lower
        or "model_not_found" in msg_lower
        or "model not found" in msg_lower
    )


class ProviderKeyPool:
    """Thread-safe per-provider API key pool with round-robin cursor and cooldowns."""

    def __init__(
        self,
        keys_by_provider: dict[str, list[str]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._keys: dict[str, list[str]] = {
            provider: list(dict.fromkeys(k.strip() for k in keys if k and k.strip()))
            for provider, keys in keys_by_provider.items()
        }
        self._cursors: dict[str, int] = {provider: 0 for provider in self._keys}
        self._cooldown_until: dict[str, float] = {}

    def iter_keys(self, provider: str) -> list[tuple[int, Optional[str]]]:
        """Return ordered `(index, key)` candidates, healthy keys first then cooling keys."""
        with self._lock:
            keys = self._keys.get(provider, [])
            if not keys:
                return [(0, None)]

            now = self._clock()
            total = len(keys)
            cursor = self._cursors.get(provider, 0) % total
            ordered_indices = [(cursor + offset) % total for offset in range(total)]

            healthy: list[tuple[int, Optional[str]]] = []
            cooling: list[tuple[int, Optional[str]]] = []
            for idx in ordered_indices:
                cd_until = self._cooldown_until.get(f"{provider}:{idx}", 0.0)
                if cd_until <= now:
                    healthy.append((idx, keys[idx]))
                else:
                    cooling.append((idx, keys[idx]))
            return [*healthy, *cooling]

    def mark_success(self, provider: str, key_index: int) -> None:
        """Pin cursor to the successful key and clear any prior cooldown."""
        with self._lock:
            keys = self._keys.get(provider, [])
            if not keys:
                return
            self._cursors[provider] = key_index % len(keys)
            self._cooldown_until.pop(f"{provider}:{key_index}", None)

    def mark_failure(
        self, provider: str, key_index: int, cooldown_seconds: float
    ) -> None:
        """Apply temporary cooldown to a failed key and advance the rotation cursor."""
        with self._lock:
            keys = self._keys.get(provider, [])
            if not keys:
                return
            if cooldown_seconds > 0:
                self._cooldown_until[f"{provider}:{key_index}"] = self._clock() + float(
                    cooldown_seconds
                )
            self._cursors[provider] = (key_index + 1) % len(keys)

    def get_summary(self) -> dict[str, int]:
        """Return configured key counts per provider without exposing any secrets."""
        with self._lock:
            return {provider: len(keys) for provider, keys in self._keys.items()}


class LLMClient:
    """Wrapper over ``litellm.completion`` with per-provider key pools, failover, and mock mode."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.models: list[str] = self.settings.llm_models_list
        self.timeout_seconds: float = float(self.settings.LLM_TIMEOUT_SECONDS)
        keys_by_provider = {
            provider: self.settings.get_provider_api_keys(provider)
            for provider in ("gemini", "groq", "openai")
        }
        self.key_pool = ProviderKeyPool(
            keys_by_provider, clock=clock or time.monotonic
        )
        self._all_secrets: list[str] = sorted(
            {k for keys in keys_by_provider.values() for k in keys if k},
            key=len,
            reverse=True,
        )
        self._unsupported_lock = threading.Lock()
        self._models_without_reasoning_effort: set[str] = set()
        self._models_without_json_object: set[str] = set()
        self._model_cooldown_until: dict[str, float] = {}
        self._clock = clock or time.monotonic
        self.last_model_used: Optional[str] = None
        self.last_used_route: Optional[tuple[str, str]] = None

    def _build_completion_kwargs(
        self,
        model: str,
        api_key: Optional[str],
        *,
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        json_mode: bool = False,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "timeout": self.timeout_seconds,
            "num_retries": 0,
        }
        if api_key:
            kwargs["api_key"] = api_key
        if max_tokens is not None:
            kwargs["max_tokens"] = int(max_tokens)
        provider = _detect_provider(model)
        # OpenAI Python SDK (used by LiteLLM for groq/ and openai/) defaults to max_retries=2,
        # which silently multiplies timeouts/429s into 3x calls with backoff before raising.
        if provider in ("groq", "openai"):
            kwargs["max_retries"] = 0
        if reasoning_effort:
            with self._unsupported_lock:
                skip_reasoning = model in self._models_without_reasoning_effort
            if not skip_reasoning:
                kwargs["reasoning_effort"] = reasoning_effort
                # LiteLLM's client-side validator rejects reasoning_effort on groq/
                # unless explicitly allowed, even though Groq's OpenAI-compatible API supports it.
                if provider == "groq":
                    kwargs["allowed_openai_params"] = ["reasoning_effort"]
        if json_mode and provider == "groq":
            with self._unsupported_lock:
                skip_json = model in self._models_without_json_object
            if not skip_json:
                kwargs["response_format"] = {"type": "json_object"}
        return kwargs

    def _invoke_completion(
        self,
        *,
        task: str,
        model: str,
        messages: list[dict[str, str]],
        attempt: int,
        kwargs: dict[str, Any],
    ) -> Any:
        """Invoke ``litellm.completion`` with per-attempt latency logging and safe kwarg fallback."""
        call_kwargs = dict(kwargs)
        while True:
            t0 = time.perf_counter()
            try:
                response = litellm.completion(
                    model=model, messages=messages, **call_kwargs
                )
            except Exception as exc:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if "reasoning_effort" in call_kwargs and _is_unsupported_kwarg_error(
                    exc, "reasoning_effort"
                ):
                    logger.info(
                        "[LLM] task=%s model=%s attempt=%d elapsed_ms=%.1f "
                        "reasoning_effort_unsupported=true; retrying without reasoning_effort",
                        task,
                        model,
                        attempt,
                        elapsed_ms,
                    )
                    with self._unsupported_lock:
                        self._models_without_reasoning_effort.add(model)
                    call_kwargs.pop("reasoning_effort", None)
                    call_kwargs.pop("allowed_openai_params", None)
                    continue
                if "response_format" in call_kwargs and _is_unsupported_kwarg_error(
                    exc, "response_format"
                ):
                    logger.info(
                        "[LLM] task=%s model=%s attempt=%d elapsed_ms=%.1f "
                        "response_format_unsupported=true; retrying without response_format",
                        task,
                        model,
                        attempt,
                        elapsed_ms,
                    )
                    with self._unsupported_lock:
                        self._models_without_json_object.add(model)
                    call_kwargs.pop("response_format", None)
                    continue

                logger.info(
                    "[LLM] task=%s model=%s attempt=%d elapsed_ms=%.1f status=error err=%s",
                    task,
                    model,
                    attempt,
                    elapsed_ms,
                    type(exc).__name__,
                )
                raise

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            logger.info(
                "[LLM] task=%s model=%s attempt=%d elapsed_ms=%.1f status=ok",
                task,
                model,
                attempt,
                elapsed_ms,
            )
            return response

    def get_pool_summary(self) -> dict[str, int]:
        """Return key counts per provider (never exposes raw API keys)."""
        return self.key_pool.get_summary()

    def _sanitize_error_text(self, text: str) -> str:
        """Redact any configured raw API keys from exception/log messages."""
        sanitized = text
        for secret in self._all_secrets:
            if secret in sanitized:
                sanitized = sanitized.replace(secret, "[REDACTED]")
        return sanitized

    @staticmethod
    def _extract_content(response: Any) -> str:
        """Extract assistant message text from object-attribute or dict LiteLLM responses."""
        try:
            choices = (
                response["choices"]
                if isinstance(response, dict)
                else response.choices
            )
            if not choices:
                raise ValueError("LLM response contained no choices")

            first_choice = choices[0]
            message = (
                first_choice["message"]
                if isinstance(first_choice, dict)
                else first_choice.message
            )
            content = (
                message["content"]
                if isinstance(message, dict)
                else message.content
            )
        except (KeyError, IndexError, AttributeError, TypeError) as exc:
            raise ValueError(f"Malformed LLM response structure: {exc}") from exc

        if content is None or not isinstance(content, str) or not content.strip():
            raise ValueError("LLM response content is empty or None")

        return content

    @staticmethod
    def _strip_code_fences(raw_text: str) -> str:
        """Strip optional markdown code fences surrounding JSON output."""
        text = raw_text.strip()
        match = _CODE_FENCE_RE.match(text)
        if match:
            return match.group(1).strip()
        fence_search = re.search(
            r"```(?:json|JSON)?\s*\n?(.*?)\n?\s*```", text, re.DOTALL
        )
        if fence_search:
            return fence_search.group(1).strip()
        return text

    @classmethod
    def _extract_json_string(cls, raw_text: str) -> str:
        """Extract the outermost JSON object from fenced or prose-wrapped LLM output."""
        text = cls._strip_code_fences(raw_text)
        start = text.find("{")
        if start == -1:
            return text

        depth = 0
        in_string = False
        escape = False
        for idx in range(start, len(text)):
            ch = text[idx]
            if escape:
                escape = False
                continue
            if ch == "\\" and in_string:
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if not in_string:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return text[start : idx + 1]

        end = text.rfind("}")
        if end > start:
            return text[start : end + 1]
        return text

    @staticmethod
    def _normalize_intent_value(raw: Any) -> str:
        if isinstance(raw, Intent):
            return raw.value
        if not isinstance(raw, str) or not raw.strip():
            return Intent.GENERAL_SUPPORT.value
        cleaned = re.sub(r"[\s\-]+", "_", raw.strip()).upper()
        cleaned = cleaned.replace("INQUIRY", "ENQUIRY")
        valid_values = {item.value for item in Intent}
        if cleaned in valid_values:
            return cleaned
        aliases = {
            "BULK": Intent.BULK_PURCHASE.value,
            "DISCOUNT": Intent.DISCOUNT_REQUEST.value,
            "APPOINTMENT": Intent.APPOINTMENT_BOOKING.value,
            "BOOKING": Intent.APPOINTMENT_BOOKING.value,
            "ORDER": Intent.ORDER_STATUS.value,
            "PAYMENT": Intent.PAYMENT_ENQUIRY.value,
            "INVENTORY": Intent.INVENTORY_ENQUIRY.value,
            "PRODUCT": Intent.PRODUCT_ENQUIRY.value,
            "SUPPORT": Intent.GENERAL_SUPPORT.value,
        }
        return aliases.get(cleaned, Intent.GENERAL_SUPPORT.value)

    @staticmethod
    def _normalize_priority_value(raw: Any) -> str:
        if isinstance(raw, Priority):
            return raw.value
        if isinstance(raw, str) and raw.strip():
            upper = raw.strip().upper()
            if upper in {p.value for p in Priority}:
                return upper
        return Priority.MEDIUM.value

    @staticmethod
    def _normalize_language_value(raw: Any) -> str:
        if not isinstance(raw, str) or not raw.strip():
            return "en"
        lower = raw.strip().lower().replace("-", "_")
        if lower in ("hi_latn", "hinglish", "roman_hindi", "hi_roman"):
            return "hi_latn"
        if lower in ("mr_latn", "roman_marathi", "mr_roman", "marathish"):
            return "mr_latn"
        if lower in ("hi", "hindi", "hin") or lower.startswith("hi_"):
            return "hi"
        if lower in ("mr", "marathi", "mar") or lower.startswith("mr_"):
            return "mr"
        if lower in ("en", "english", "eng") or lower.startswith("en_"):
            return "en"
        return "en"

    @staticmethod
    def _coerce_budget_inr(raw: Any) -> Optional[int]:
        if raw is None or isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return raw if raw >= 0 else None
        if isinstance(raw, float):
            val = int(round(raw))
            return val if val >= 0 else None
        if isinstance(raw, str):
            text = raw.strip().lower()
            if not text:
                return None
            multiplier = 1.0
            if any(tok in text for tok in ("lakh", "lakhs", "lac", "lacs")):
                multiplier = 100000.0
            elif re.search(r"\d\s*k\b", text):
                multiplier = 1000.0
            cleaned = re.sub(r"(?:₹|rs\.?|inr|lakh|lakhs|lac|lacs|/[-=]?|,)", "", text)
            match = re.search(r"(\d+(?:\.\d+)?)", cleaned)
            if not match:
                return None
            num = float(match.group(1)) * multiplier
            val = int(round(num))
            return val if val >= 0 else None
        return None

    @staticmethod
    def _coerce_confidence(raw: Any) -> float:
        if raw is None or isinstance(raw, bool):
            return 0.8
        val: Optional[float] = None
        had_percent = False
        if isinstance(raw, (int, float)):
            val = float(raw)
        elif isinstance(raw, str):
            text = raw.strip()
            if "%" in text:
                had_percent = True
                text = text.replace("%", "")
            match = re.search(r"-?\d+(?:\.\d+)?", text)
            if match:
                val = float(match.group(0))
        if val is None:
            return 0.8
        if had_percent or (1.0 < val <= 100.0):
            val = val / 100.0
        return max(0.0, min(1.0, val))

    @staticmethod
    def _coerce_lead_score(raw: Any) -> int:
        if raw is None or isinstance(raw, bool):
            return 50
        val: Optional[int] = None
        if isinstance(raw, int):
            val = raw
        elif isinstance(raw, float):
            val = int(round(raw))
        elif isinstance(raw, str):
            match = re.search(r"-?\d+(?:\.\d+)?", raw.strip())
            if match:
                val = int(round(float(match.group(0))))
        if val is None:
            return 50
        return max(0, min(100, val))

    @staticmethod
    def _coerce_quantity(raw: Any) -> Optional[int]:
        if raw is None or isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return raw if raw > 0 else None
        if isinstance(raw, float):
            val = int(round(raw))
            return val if val > 0 else None
        if isinstance(raw, str):
            match = re.search(r"(\d+(?:\.\d+)?)", raw.strip())
            if match:
                val = int(round(float(match.group(1))))
                return val if val > 0 else None
        return None

    @staticmethod
    def _coerce_discount_pct(raw: Any) -> Optional[float]:
        if raw is None or isinstance(raw, bool):
            return None
        if isinstance(raw, (int, float)):
            val = float(raw)
            return val if val >= 0.0 else None
        if isinstance(raw, str):
            match = re.search(r"(-?\d+(?:\.\d+)?)", raw.strip())
            if match:
                val = float(match.group(1))
                return val if val >= 0.0 else None
        return None

    @classmethod
    def _normalize_json_payload(
        cls, data: dict[str, Any], response_model: Type[T]
    ) -> dict[str, Any]:
        """Normalize provider JSON quirks for QualificationResult before Pydantic validation."""
        if response_model is not QualificationResult:
            return data

        out = dict(data)
        out["language"] = cls._normalize_language_value(out.get("language"))
        out["intent"] = cls._normalize_intent_value(out.get("intent"))

        raw_sec = out.get("secondary_intents")
        if raw_sec is None:
            out["secondary_intents"] = []
        elif isinstance(raw_sec, str):
            out["secondary_intents"] = [cls._normalize_intent_value(raw_sec)]
        elif isinstance(raw_sec, list):
            out["secondary_intents"] = list(
                dict.fromkeys(cls._normalize_intent_value(item) for item in raw_sec)
            )
        else:
            out["secondary_intents"] = []

        raw_entities = out.get("extracted_entities")
        entities_out = dict(raw_entities) if isinstance(raw_entities, dict) else {}
        if "quantity" in entities_out and entities_out["quantity"] is not None:
            coerced_qty = cls._coerce_quantity(entities_out["quantity"])
            if coerced_qty is not None:
                entities_out["quantity"] = coerced_qty
            else:
                entities_out.pop("quantity", None)
        if "discount_pct" in entities_out and entities_out["discount_pct"] is not None:
            coerced_disc = cls._coerce_discount_pct(entities_out["discount_pct"])
            if coerced_disc is not None:
                entities_out["discount_pct"] = coerced_disc
            else:
                entities_out.pop("discount_pct", None)
        out["extracted_entities"] = entities_out

        out["budget_inr"] = cls._coerce_budget_inr(out.get("budget_inr"))
        out["priority"] = cls._normalize_priority_value(out.get("priority"))
        out["confidence"] = cls._coerce_confidence(out.get("confidence"))
        out["lead_score"] = cls._coerce_lead_score(out.get("lead_score"))

        nba = out.get("next_best_action")
        out["next_best_action"] = str(nba).strip() if nba is not None else ""

        raw_esc = out.get("needs_escalation")
        if isinstance(raw_esc, str):
            out["needs_escalation"] = raw_esc.strip().lower() in ("true", "1", "yes")
        else:
            out["needs_escalation"] = bool(raw_esc) if raw_esc is not None else False

        esc_reason = out.get("escalation_reason")
        out["escalation_reason"] = (
            str(esc_reason).strip() if isinstance(esc_reason, str) and esc_reason.strip() else None
        )
        return out

    def _call_with_failover(
        self,
        operation_name: str,
        execute_on_route: Callable[[str, Optional[str], str], Any],
    ) -> Any:
        """Iterate models -> per-provider key pool with retry-then-rotate failover."""
        models = self.models or self.settings.llm_models_list
        if not models:
            raise RuntimeError("No LLM models configured in LLM_MODELS")

        now = self._clock()
        active_models = [
            m for m in models if self._model_cooldown_until.get(m, 0.0) <= now
        ]
        # Fall back to trying all models if every configured model is cooling down
        ordered_models = active_models or list(models)

        model_failures: list[str] = []
        for model in ordered_models:
            provider = _detect_provider(model)
            key_candidates = self.key_pool.iter_keys(provider)
            key_failures: list[str] = []
            model_missing = False

            for key_idx, api_key in key_candidates:
                key_label = (
                    f"{provider}#{key_idx + 1}" if api_key else f"{provider}#default"
                )
                max_attempts = (
                    1 + max(0, int(self.settings.LLM_KEY_RETRIES))
                    if api_key is not None
                    else 1
                )

                for attempt in range(max_attempts):
                    try:
                        result = execute_on_route(model, api_key, key_label)
                        self.key_pool.mark_success(provider, key_idx)
                        self._model_cooldown_until.pop(model, None)
                        self.last_model_used = model
                        self.last_used_route = (model, key_label)
                        logger.info(
                            "LLM %s succeeded with model=%s key=%s (attempt %d)",
                            operation_name,
                            model,
                            key_label,
                            attempt + 1,
                        )
                        return result
                    except _JsonValidationExhaustedError as exc:
                        safe_msg = self._sanitize_error_text(str(exc))
                        logger.warning(
                            "LLM %s JSON validation exhausted on model=%s key=%s: %s",
                            operation_name,
                            model,
                            key_label,
                            safe_msg,
                        )
                        self.key_pool.mark_failure(
                            provider,
                            key_idx,
                            float(self.settings.LLM_KEY_COOLDOWN_SECONDS),
                        )
                        key_failures.append(f"{key_label}: {safe_msg}")
                        break
                    except Exception as exc:
                        auth_err = _is_auth_error(exc)
                        not_found_err = _is_model_not_found_error(exc)
                        safe_msg = self._sanitize_error_text(str(exc))
                        logger.warning(
                            "LLM %s failed on model=%s key=%s (attempt %d/%d, auth_error=%s, not_found=%s): %s",
                            operation_name,
                            model,
                            key_label,
                            attempt + 1,
                            max_attempts,
                            auth_err,
                            not_found_err,
                            safe_msg,
                        )
                        if not_found_err:
                            cooldown = max(
                                float(self.settings.LLM_KEY_COOLDOWN_SECONDS), 300.0
                            )
                            self._model_cooldown_until[model] = self._clock() + cooldown
                            self.key_pool.mark_failure(provider, key_idx, cooldown)
                            key_failures.append(f"{key_label}: {safe_msg}")
                            model_missing = True
                            break
                        if not auth_err and (attempt + 1) < max_attempts:
                            delay = float(self.settings.LLM_RETRY_DELAY_SECONDS)
                            if delay > 0:
                                time.sleep(delay)
                            continue

                        base_cd = float(self.settings.LLM_KEY_COOLDOWN_SECONDS)
                        cooldown = max(base_cd, 300.0) if auth_err else base_cd
                        self.key_pool.mark_failure(provider, key_idx, cooldown)
                        key_failures.append(f"{key_label}: {safe_msg}")
                        break
                if model_missing:
                    break

            summary_err = "; ".join(key_failures)
            logger.warning(
                "LLM %s exhausted all keys for model=%s (%s)",
                operation_name,
                model,
                summary_err,
            )
            model_failures.append(f"{model}: {summary_err}")

        raise RuntimeError(
            f"All configured LLM models failed for {operation_name}: {'; '.join(model_failures)}"
        )

    def complete_text(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        task: str = "complete_text",
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ) -> str:
        """Generate a plain-text completion, failing over across keys and configured models."""
        if self.settings.LLM_MODE == "mock":
            self.last_model_used = "mock"
            self.last_used_route = ("mock", "mock#1")
            return self._mock_complete_text(system_prompt, user_prompt)

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        def _run(model: str, api_key: Optional[str], _key_label: str) -> str:
            kwargs = self._build_completion_kwargs(
                model,
                api_key,
                max_tokens=max_tokens,
                reasoning_effort=reasoning_effort,
                json_mode=False,
            )
            response = self._invoke_completion(
                task=task,
                model=model,
                messages=messages,
                attempt=1,
                kwargs=kwargs,
            )
            return self._extract_content(response)

        return self._call_with_failover(task, _run)

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        response_model: Type[T],
        *,
        task: str = "complete_json",
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ) -> T:
        """Generate structured JSON validated against ``response_model`` with failover."""
        if self.settings.LLM_MODE == "mock":
            self.last_model_used = "mock"
            self.last_used_route = ("mock", "mock#1")
            return self._build_mock_model(user_prompt, response_model)

        schema_json = json.dumps(response_model.model_json_schema(), ensure_ascii=False)
        augmented_system = (
            f"{system_prompt}\n\n"
            "Respond ONLY with valid JSON conforming to this JSON Schema "
            f"(no extra commentary):\n{schema_json}"
        ).strip()

        def _run(model: str, api_key: Optional[str], key_label: str) -> T:
            kwargs = self._build_completion_kwargs(
                model,
                api_key,
                max_tokens=max_tokens,
                reasoning_effort=reasoning_effort,
                json_mode=True,
            )
            attempt_messages: list[dict[str, str]] = [
                {"role": "system", "content": augmented_system},
                {"role": "user", "content": user_prompt},
            ]

            for attempt in range(2):
                response = self._invoke_completion(
                    task=task,
                    model=model,
                    messages=attempt_messages,
                    attempt=attempt + 1,
                    kwargs=kwargs,
                )
                raw_content = ""
                try:
                    raw_content = self._extract_content(response)
                    cleaned = self._extract_json_string(raw_content)
                    raw_obj = json.loads(cleaned)
                    if isinstance(raw_obj, dict):
                        normalized = self._normalize_json_payload(raw_obj, response_model)
                        return response_model.model_validate(normalized)
                    return response_model.model_validate(raw_obj)
                except (ValidationError, json.JSONDecodeError, ValueError) as exc:
                    logger.warning(
                        "LLM JSON validation failed on model=%s key=%s (attempt %d): %s",
                        model,
                        key_label,
                        attempt + 1,
                        self._sanitize_error_text(str(exc)),
                    )
                    if attempt == 0:
                        attempt_messages = [
                            *attempt_messages,
                            {"role": "assistant", "content": raw_content or ""},
                            {
                                "role": "user",
                                "content": (
                                    "Your previous response failed validation with error: "
                                    f"{exc}. Return ONLY valid JSON matching the schema."
                                ),
                            },
                        ]
                        continue
                    raise _JsonValidationExhaustedError(str(exc)) from exc

            raise _JsonValidationExhaustedError("Exceeded JSON validation retries")

        return self._call_with_failover(task, _run)

    def _build_mock_model(self, user_prompt: str, response_model: Type[T]) -> T:
        """Return a deterministic valid instance of ``response_model`` without network calls."""
        if response_model is QualificationResult:
            return self._mock_qualification_result(user_prompt)  # type: ignore[return-value]
        if response_model is ConversationSummary:
            return self._mock_conversation_summary(user_prompt)  # type: ignore[return-value]
        return self._synthesize_model(response_model)

    @staticmethod
    def _extract_section(prompt: str, header: str) -> Optional[str]:
        """Extract text following a section header up to the next `---` delimiter or EOF."""
        pattern = re.compile(
            rf"{re.escape(header)}\s*\n?(.*?)(?:\n---|\Z)",
            re.IGNORECASE | re.DOTALL,
        )
        match = pattern.search(prompt)
        if match:
            return match.group(1).strip()
        return None

    @staticmethod
    def _infer_language(text: str) -> str:
        return detect_language_and_script(text)

    @staticmethod
    def _extract_product_query(text: str) -> Optional[str]:
        lower = text.lower()
        sku_match = re.search(r"\b(AFS-[A-Z]{3}-\d{3})\b", text, re.IGNORECASE)
        if sku_match:
            return sku_match.group(1).upper()

        mapping = (
            (("chair", "chairs", "ergonomic", "ergopro", "mesh", "seating", "कुर्सी", "कुर्सियां", "खुर्ची", "खुर्च्या"), "chair"),
            (("desk", "desks", "sit-stand", "standing", "motorized", "डेस्क"), "desk"),
            (("table", "tables", "conference", "टेबल"), "table"),
            (("sofa", "sofas", "lounge", "reception", "सोफा"), "sofa"),
            (("workstation", "workstations", "cluster", "modular"), "workstation"),
            (("cabinet", "cabinets", "storage"), "cabinet"),
        )
        for keywords, canonical in mapping:
            if any(kw in lower for kw in keywords):
                return canonical
        return None

    @staticmethod
    def _extract_entities(msg: str, history_text: str = "") -> dict[str, Any]:
        entities: dict[str, Any] = {}
        lower = msg.lower()

        sku_match = re.search(r"\b(AFS-[A-Z]{3}-\d{3})\b", msg, re.IGNORECASE)
        if sku_match:
            entities["sku"] = sku_match.group(1).upper()

        order_match = re.search(r"\b((?:[A-Z]{2,5}-)?ORD-\d+)\b", msg, re.IGNORECASE)
        if order_match:
            entities["order_id"] = order_match.group(1).upper()

        slot_match = re.search(r"\b(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?:\s*IST)?)\b", msg, re.IGNORECASE)
        if slot_match:
            raw_slot = " ".join(slot_match.group(1).split())
            if not raw_slot.upper().endswith("IST"):
                raw_slot = f"{raw_slot} IST"
            entities["preferred_slot"] = raw_slot

        disc_val = extract_discount_pct_from_text(msg)
        if disc_val is not None:
            entities["discount_pct"] = disc_val

        # Parse budget in INR (handles Indian commas like 2,00,000, lakhs, or k)
        budget_patterns = (
            r"(?:₹|\brs\.?|\binr)\s*(\d[\d,]*(?:\.\d+)?)\s*(lakh|lakhs|lac|lacs|k)?",
            r"\bbudget\s*(?:of|is|:|around|approx)?\s*(?:₹|\brs\.?|\binr)?\s*(\d[\d,]*(?:\.\d+)?)\s*(lakh|lakhs|lac|lacs|k)?",
            r"\b(\d[\d,]*(?:\.\d+)?)\s*(lakh|lakhs|lac|lacs)\b",
        )
        for pat in budget_patterns:
            bmatch = re.search(pat, lower)
            if bmatch:
                num = float(bmatch.group(1).replace(",", ""))
                unit = (bmatch.group(2) or "").lower()
                if unit in ("lakh", "lakhs", "lac", "lacs"):
                    num *= 100000
                elif unit == "k":
                    num *= 1000
                entities["budget_inr"] = int(round(num))
                break

        # Strip budget, slot, order_id, and discount spans before extracting quantity
        scrubbed = msg
        for pat in (
            r"\b(?:[A-Z]{2,5}-)?ORD-\d+\b",
            r"\b\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?:\s*IST)?\b",
            r"\d+(?:\.\d+)?\s*(?:%|percent|प्रतिशत|टक्के)",
            r"(?:₹|\brs\.?|\binr)\s*\d[\d,]*(?:\.\d+)?\s*(?:lakh|lakhs|lac|lacs|k)?",
            r"\bbudget\s*(?:of|is|:|around|approx)?\s*(?:₹|\brs\.?|\binr)?\s*\d[\d,]*(?:\.\d+)?\s*(?:lakh|lakhs|lac|lacs|k)?",
        ):
            scrubbed = re.sub(pat, " ", scrubbed, flags=re.IGNORECASE)

        qty_match = re.search(
            r"(?<![\d\-])\b(\d{1,4})\s*(?:units?|pcs?|pieces?|nos?|ergonomic\s+chairs?|office\s+chairs?|chairs?|desks?|tables?|sofas?|workstations?|cabinets?|कुर्सी|कुर्सियां|खुर्ची|खुर्च्या|टेबल|डेस्क)\b",
            scrubbed.lower(),
        )
        if qty_match:
            qty = int(qty_match.group(1))
            if qty > 0:
                entities["quantity"] = qty
        else:
            standalone_qty = re.search(
                r"(?:qty|quantity|need|want|order|buy|for)\s+(\d{1,4})\b",
                scrubbed.lower(),
            )
            if standalone_qty:
                qty = int(standalone_qty.group(1))
                if qty > 0:
                    entities["quantity"] = qty

        product = LLMClient._extract_product_query(msg)
        if not product and history_text:
            product = LLMClient._extract_product_query(history_text)
        if product:
            entities["product"] = product

        for city in ("pune", "mumbai", "delhi", "bengaluru", "bangalore", "hyderabad", "chennai", "nagpur", "nashik"):
            if re.search(rf"\b{city}\b", lower):
                entities["city"] = city.title()
                break

        if any(
            phrase in lower
            for phrase in (
                "payment done",
                "i have paid",
                "i paid",
                "already paid",
                "paid via upi",
                "paid ₹",
                "paid rs",
                "utr",
                "transferred",
                "bhej diya",
            )
        ):
            entities["order_confirmed"] = True

        return entities

    @staticmethod
    def _is_ambiguous_or_gibberish(msg: str, entities: dict[str, Any]) -> bool:
        lower = msg.lower().strip()
        if not lower:
            return True

        known_keywords = (
            "bulk", "wholesale", "units", "pcs", "pieces",
            "discount", "less", "offer", "bargain", "deal", "concession",
            "appointment", "visit", "showroom", "slot", "book", "meeting", "demo",
            "order", "track", "status", "delivery", "eta", "dispatch",
            "payment", "upi", "pay", "invoice", "link",
            "stock", "available", "availability", "inventory",
            "chair", "chairs", "desk", "desks", "table", "tables", "sofa", "sofas",
            "workstation", "cabinet", "furniture", "ergonomic", "ergopro",
            "price", "cost", "quote", "quotation", "catalogue", "catalog",
            "human", "manager", "owner", "agent", "representative", "escalate",
            "urgent", "complaint", "damaged", "support",
            "yes", "haan", "ha", "confirm", "accept", "proceed", "ok", "okay", "ho",
            "advance", "deposit", "gst",
            "chhut", "savalat", "savlat", "bhav", "kimmat", "kursi", "khurchi",
            "chahiye", "pahije", "batao", "sanga", "bhejo", "pathva",
            # Hindi & Marathi cues
            "कुर्सी", "कुर्सियां", "चाहिए", "ऑर्डर", "डिस्काउंट", "भाव", "स्टॉक", "पेमेंट", "अपॉइंटमेंट",
            "पाहिजे", "किती", "दर", "खुर्ची", "खुर्च्या", "सवलत", "माहिती", "ऑर्डरची", "भेट", "शोरूम",
        )
        has_known_kw = any(kw in lower for kw in known_keywords)
        has_entity = bool(
            entities.get("sku")
            or entities.get("order_id")
            or entities.get("preferred_slot")
            or entities.get("discount_pct") is not None
            or entities.get("budget_inr") is not None
            or entities.get("product")
        )
        if has_known_kw or has_entity:
            return False

        return True

    @staticmethod
    def _infer_intent(text: str, entities: Optional[dict[str, Any]] = None) -> Intent:
        lower = text.lower()
        ent = entities if entities is not None else LLMClient._extract_entities(text)

        if ent.get("discount_pct") is not None or any(
            kw in lower
            for kw in ("discount", "less", "offer", "bargain", "deal", "concession", "डिस्काउंट", "छूट", "सवलत")
        ):
            return Intent.DISCOUNT_REQUEST

        if ent.get("preferred_slot") or any(
            kw in lower
            for kw in ("appointment", "visit", "showroom", "slot", "book", "meeting", "demo", "अपॉइंटमेंट", "मुलाकात", "भेट", "शोरूम")
        ):
            return Intent.APPOINTMENT_BOOKING

        has_purchase_cue = bool(ent.get("quantity") and ent.get("product"))
        if ent.get("order_id") or any(
            kw in lower
            for kw in ("order status", "track", "where is my order", "delivery", "eta", "dispatch", "स्टेटस", "डिलीवरी", "ऑर्डरची")
        ) or ("order" in lower and not has_purchase_cue and "bulk" not in lower):
            return Intent.ORDER_STATUS

        if any(
            kw in lower
            for kw in ("payment", "upi", "pay", "invoice", "link", "पेमेंट", "यूपीआई", "लिंक")
        ):
            return Intent.PAYMENT_ENQUIRY

        qty = ent.get("quantity")
        budget = ent.get("budget_inr")
        if (
            any(kw in lower for kw in ("bulk", "wholesale", "बल्क", "थोक"))
            or (isinstance(qty, int) and qty >= 5)
            or (isinstance(budget, int) and budget >= 100000)
        ):
            return Intent.BULK_PURCHASE

        if any(
            kw in lower
            for kw in ("stock", "available", "availability", "inventory", "स्टॉक", "उपलब्ध")
        ):
            return Intent.INVENTORY_ENQUIRY

        if any(
            kw in lower
            for kw in ("complaint", "support", "issue", "damaged", "human", "manager", "owner", "escalate")
        ):
            return Intent.GENERAL_SUPPORT

        if ent.get("product") or any(
            kw in lower
            for kw in ("price", "cost", "quote", "quotation", "furniture", "catalogue", "catalog", "भाव", "किंमत", "दर", "चाहिए", "पाहिजे", "माहिती")
        ):
            return Intent.PRODUCT_ENQUIRY

        return Intent.GENERAL_SUPPORT

    def _mock_qualification_result(self, user_prompt: str) -> QualificationResult:
        current_msg = self._extract_section(user_prompt, "Current customer message:") or user_prompt
        history_text = self._extract_section(user_prompt, "Conversation history:") or ""

        language = self._infer_language(current_msg)
        entities = self._extract_entities(current_msg, history_text=history_text)
        entities["source"] = "mock"

        lower = current_msg.lower()
        explicit_escalation = any(
            kw in lower
            for kw in (
                "urgent",
                "manager",
                "human",
                "owner",
                "representative",
                "escalate",
                "complaint",
                "damaged",
                "talk to someone",
                "speak to someone",
                "talk to a person",
                "speak to a person",
                "customer support",
                "मैनेजर",
                "इंसान",
                "व्यवस्थापक",
            )
        )

        if self._is_ambiguous_or_gibberish(current_msg, entities) and not explicit_escalation:
            return QualificationResult(
                language=language,
                intent=Intent.GENERAL_SUPPORT,
                secondary_intents=[],
                extracted_entities=entities,
                budget_inr=None,
                priority=Priority.MEDIUM,
                confidence=0.45,
                lead_score=30,
                next_best_action="escalate_ambiguous_enquiry",
                needs_escalation=True,
                escalation_reason="Low confidence: ambiguous or unclear customer message",
            )

        intent = self._infer_intent(current_msg, entities=entities)
        secondary_intents: list[Intent] = []
        qty = entities.get("quantity")
        has_quote_cue = any(
            kw in lower for kw in ("quote", "quotation", "price", "bulk", "wholesale")
        ) or (isinstance(qty, int) and qty > 0 and bool(entities.get("product")))
        has_appt_cue = bool(entities.get("preferred_slot")) or any(
            kw in lower for kw in ("appointment", "visit", "showroom", "slot", "book", "meeting", "demo")
        )
        if intent == Intent.APPOINTMENT_BOOKING and has_quote_cue:
            intent = Intent.BULK_PURCHASE if (isinstance(qty, int) and qty >= 5) else Intent.PRODUCT_ENQUIRY
            secondary_intents.append(Intent.APPOINTMENT_BOOKING)
        elif intent in (Intent.BULK_PURCHASE, Intent.PRODUCT_ENQUIRY, Intent.DISCOUNT_REQUEST) and has_appt_cue:
            secondary_intents.append(Intent.APPOINTMENT_BOOKING)

        if intent == Intent.DISCOUNT_REQUEST and (isinstance(qty, int) and qty >= 5 or "bulk" in lower):
            if Intent.BULK_PURCHASE not in secondary_intents:
                secondary_intents.append(Intent.BULK_PURCHASE)

        budget_inr = entities.get("budget_inr")
        if budget_inr is None and intent == Intent.BULK_PURCHASE and isinstance(qty, int) and qty >= 10:
            # Estimate indicative budget only when quantity is large and no budget was stated
            budget_inr = None

        discount_pct = entities.get("discount_pct")
        discount_escalation = isinstance(discount_pct, (int, float)) and discount_pct > 10.0
        needs_escalation = explicit_escalation or discount_escalation

        reasons: list[str] = []
        if explicit_escalation:
            reasons.append("Customer requested urgent or human assistance")
        if discount_escalation:
            reasons.append(f"Requested {discount_pct}% discount exceeds auto-approval limit")

        priority = (
            Priority.HIGH
            if needs_escalation
            or intent == Intent.BULK_PURCHASE
            or (isinstance(budget_inr, int) and budget_inr >= 100000)
            else Priority.MEDIUM
        )

        if intent == Intent.BULK_PURCHASE or (isinstance(budget_inr, int) and budget_inr >= 100000):
            lead_score = 88
        elif intent in (Intent.DISCOUNT_REQUEST, Intent.APPOINTMENT_BOOKING, Intent.PAYMENT_ENQUIRY):
            lead_score = 78
        elif intent in (Intent.PRODUCT_ENQUIRY, Intent.INVENTORY_ENQUIRY, Intent.ORDER_STATUS):
            lead_score = 70
        else:
            lead_score = 55

        return QualificationResult(
            language=language,
            intent=intent,
            secondary_intents=secondary_intents,
            extracted_entities=entities,
            budget_inr=budget_inr,
            priority=priority,
            confidence=0.90,
            lead_score=lead_score,
            next_best_action=f"handle_{intent.value.lower()}",
            needs_escalation=needs_escalation,
            escalation_reason="; ".join(reasons) if reasons else None,
        )

    def _mock_conversation_summary(self, user_prompt: str) -> ConversationSummary:
        intent = self._infer_intent(user_prompt)
        return ConversationSummary(
            intent=intent,
            budget_inr=75000,
            products=["Ergonomic Office Chair"],
            actions_taken=["qualified_lead"],
            lead_score=70,
            next_best_action=f"follow_up_{intent.value.lower()}",
            current_stage=LeadStage.QUALIFIED,
            sentiment="positive",
            owner_brief="Mock conversation summary generated for customer enquiry.",
        )

    def _mock_complete_text(self, system_prompt: str, user_prompt: str) -> str:
        """Return grounded mock text in en/hi/hi_latn/mr/mr_latn when invoked by compose_reply."""
        lang_match = re.search(
            r"^Target language:\s*(en|hi_latn|hi|mr_latn|mr)\b",
            user_prompt,
            re.IGNORECASE | re.MULTILINE,
        )
        if not lang_match:
            snippet = " ".join(user_prompt.strip().split())[:120]
            if snippet:
                return f"[MOCK LLM RESPONSE] Acknowledged request: {snippet}"
            return "[MOCK LLM RESPONSE] Request acknowledged."

        language = lang_match.group(1).lower()
        escalated_match = re.search(r"^Escalated:\s*(true|false)\b", user_prompt, re.IGNORECASE | re.MULTILINE)
        escalated = bool(escalated_match and escalated_match.group(1).lower() == "true")

        action_json_str = self._extract_section(user_prompt, "Business action result JSON:") or "{}"
        try:
            action_data: dict[str, Any] = json.loads(action_json_str)
        except json.JSONDecodeError:
            action_data = {}

        escalation_notice = {
            "en": "A specialist manager is reviewing your request and will get back to you shortly.",
            "hi": "हमारे विशेषज्ञ और मैनेजर आपके अनुरोध की समीक्षा कर रहे हैं और शीघ्र ही आपसे संपर्क करेंगे।",
            "hi_latn": "Hamare specialist manager aapki request review kar rahe hain aur jaldi hi aapse contact karenge.",
            "mr": "आमचे तज्ज्ञ आणि व्यवस्थापक तुमच्या विनंतीचे पुनरावलोकन करत आहेत आणि लवकरच तुमच्याशी संपर्क साधतील.",
            "mr_latn": "Amche specialist manager tumchi request review karat aahet ani lavkarach tumchyashi sampark sadhtil.",
        }[language]

        parts: list[str] = []

        def _append_action_text(data: dict[str, Any]) -> None:
            if data.get("action") == "payment_link_pending_approval":
                qid = data.get("quote_id") or ""
                if language == "hi":
                    parts.append(
                        f"आपका डिस्काउंट अनुरोध ({qid}) अभी ओनर की मंजूरी के लिए लंबित है। मंजूरी मिलने पर हम तुरंत पेमेंट लिंक साझा करेंगे।"
                    )
                elif language == "hi_latn":
                    parts.append(
                        f"Aapka discount request ({qid}) abhi owner approval ke liye pending hai. Approval milte hi hum payment link share karenge."
                    )
                elif language == "mr":
                    parts.append(
                        f"तुमची सवलत विनंती ({qid}) अजून ओनरच्या मंजुरीसाठी प्रलंबित आहे. मंजुरी मिळाल्यावर आम्ही पेमेंट लिंक शेअर करू."
                    )
                elif language == "mr_latn":
                    parts.append(
                        f"Tumchi discount request ({qid}) ajun owner approval sathi pending aahe. Approval milalyavar aamhi payment link share karu."
                    )
                else:
                    parts.append(
                        f"Your discount request ({qid}) is still awaiting owner approval. We will share the payment link as soon as it is approved."
                    )

            elif data.get("action") == "quote_accepted":
                qid = data.get("quote_id") or data.get("reference_id") or ""
                url = data.get("payment_url") or ""
                amt = data.get("amount_inr")
                if language == "hi":
                    parts.append(
                        f"धन्यवाद! आपका कोटेशन {qid} स्वीकार (ACCEPTED) कर लिया गया है। कृपया ₹{amt} का भुगतान इस लिंक से करें: {url}। भुगतान के बाद कृपया UTR नंबर साझा करें।"
                    )
                elif language == "hi_latn":
                    parts.append(
                        f"Dhanyavaad! Aapka quotation {qid} ACCEPTED mark ho gaya hai. Kripya ₹{amt} ka payment is link se karein: {url}. Payment ke baad UTR share karein."
                    )
                elif language == "mr":
                    parts.append(
                        f"धन्यवाद! तुमचे कोटेशन {qid} स्वीकारले (ACCEPTED) गेले आहे. कृपया ₹{amt} चे पेमेंट या लिंकवरून करा: {url}. पेमेंट झाल्यावर UTR नंबर शेअर करा."
                    )
                elif language == "mr_latn":
                    parts.append(
                        f"Dhanyavaad! Tumche quotation {qid} ACCEPTED jhale aahe. Krupaya ₹{amt} che payment ya link varun kara: {url}. Payment nantar UTR share kara."
                    )
                else:
                    parts.append(
                        f"Thank you! Quotation {qid} is marked ACCEPTED. Please complete payment of ₹{amt} using this link: {url} and share the UTR once paid."
                    )

            elif data.get("quote_id"):
                qid = data["quote_id"]
                prod = data.get("product_name", data.get("sku", "Product"))
                qty = data.get("quantity", 1)
                disc = data.get("discount_pct", 0)
                gst = data.get("gst_inr", 0)
                total = data.get("total_inr", 0)
                in_stock = data.get("in_stock", True)
                avail = data.get("available_stock")
                backorder = data.get("backorder_qty", 0)
                dispatch_days = data.get("estimated_dispatch_days", 2)
                if language == "hi":
                    msg = f"{prod} ({qty} नग) के लिए आपका कोटेशन {qid} तैयार है: छूट {disc}%, 18% GST ₹{gst}, कुल राशि ₹{total}।"
                    if not in_stock:
                        msg += f" (स्टॉक में {avail} नग उपलब्ध, {backorder} नग बैकऑर्डर; अनुमानित डिस्पैच {dispatch_days} दिन)"
                elif language == "hi_latn":
                    msg = f"{prod} ({qty} units) ke liye aapka quotation {qid} ready hai: discount {disc}%, 18% GST ₹{gst}, total ₹{total}."
                    if not in_stock:
                        msg += f" (Stock mein {avail} units available, {backorder} backorder; dispatch {dispatch_days} days)"
                elif language == "mr":
                    msg = f"{prod} ({qty} नग) साठी तुमचे कोटेशन {qid} तयार आहे: सवलत {disc}%, 18% GST ₹{gst}, एकूण रक्कम ₹{total}."
                    if not in_stock:
                        msg += f" (स्टॉकमध्ये {avail} नग उपलब्ध, {backorder} नग बॅकऑर्डर; अंदाजे डिस्पॅच {dispatch_days} दिवस)"
                elif language == "mr_latn":
                    msg = f"{prod} ({qty} units) sathi tumche quotation {qid} tayar aahe. Bulk discount: {disc}%, 18% GST ₹{gst}, ekun rakkam ₹{total}."
                    if not in_stock:
                        msg += f" (Haa, {avail} units stock madhe available aahet, {backorder} backorder; dispatch {dispatch_days} divas)"
                else:
                    msg = f"Quotation {qid} for {qty}x {prod}: {disc}% discount, 18% GST ₹{gst}, total ₹{total}."
                    if not in_stock:
                        msg += f" Note: {avail} units in stock, {backorder} on backorder (estimated dispatch: {dispatch_days} days)."
                parts.append(msg)

            elif data.get("action") == "quotation_needs_details":
                items = data.get("matching_items") or []
                item_desc = ", ".join(
                    f"{it.get('name')} ({it.get('sku')}, ₹{it.get('unit_price_inr')}, stock {it.get('stock_qty')})"
                    for it in items[:3]
                )
                missing = ", ".join(data.get("missing_fields") or ["quantity"])
                if language == "hi":
                    parts.append(f"सटीक कोटेशन के लिए कृपया {missing} बताएं। उपलब्ध उत्पाद: {item_desc or 'कैटलॉग उपलब्ध है'}।")
                elif language == "mr":
                    parts.append(f"अचूक कोटेशनसाठी कृपया {missing} कळवा. उपलब्ध उत्पादने: {item_desc or 'कॅटलॉग उपलब्ध आहे'}.")
                else:
                    parts.append(f"To prepare your exact quotation, please share the {missing}. Matching items: {item_desc or 'see catalogue'}.")

            elif data.get("action") == "inventory_lookup":
                items = data.get("items") or []
                if items:
                    summary_str = "; ".join(
                        f"{it['name']} (SKU {it['sku']}, ₹{it['unit_price_inr']}, stock: {it['stock_qty']})"
                        for it in items[:4]
                    )
                    if language == "hi":
                        parts.append(f"हमारे पास उपलब्ध उत्पाद: {summary_str}।")
                    elif language == "mr":
                        parts.append(f"आमच्याकडे उपलब्ध उत्पादने: {summary_str}.")
                    else:
                        parts.append(f"Here is what we currently have in stock: {summary_str}.")
                else:
                    if language == "hi":
                        parts.append("माफ़ कीजिए, इस खोज के लिए कोई उत्पाद नहीं मिला।")
                    elif language == "mr":
                        parts.append("माफ करा, या शोधासाठी कोणतेही उत्पादन सापडले नाही.")
                    else:
                        parts.append("Sorry, I could not find matching items for that query.")

            elif data.get("status") == "slot_unavailable":
                req_slot = data.get("requested_slot") or "that slot"
                slots = ", ".join(data.get("available_slots") or []) or "none available"
                if language == "hi":
                    parts.append(f"माफ़ कीजिए, {req_slot} पहले से बुक है। उपलब्ध स्लॉट: {slots}।")
                elif language == "mr":
                    parts.append(f"माफ करा, {req_slot} ही वेळ आधीच बुक आहे. उपलब्ध स्लॉट: {slots}.")
                else:
                    parts.append(f"Sorry, {req_slot} is already booked. Available showroom slots: {slots}.")

            elif data.get("appointment_id"):
                aid = data["appointment_id"]
                slot = data.get("slot")
                if language == "hi":
                    parts.append(f"आपकी शोरूम विज़िट ({aid}) {slot} के लिए कन्फर्म हो गई है।")
                elif language == "mr":
                    parts.append(f"तुमची शोरूम भेट ({aid}) {slot} साठी निश्चित झाली आहे.")
                else:
                    parts.append(f"Your showroom appointment {aid} is confirmed for {slot}.")

            elif data.get("action") == "appointment_slots_offered":
                slots = ", ".join(data.get("available_slots") or [])
                if language == "hi":
                    parts.append(f"कृपया शोरूम विज़िट के लिए एक स्लॉट चुनें: {slots}।")
                elif language == "mr":
                    parts.append(f"कृपया शोरूम भेटीसाठी यापैकी एक वेळ निवडा: {slots}.")
                else:
                    parts.append(f"Please choose one of our available showroom slots: {slots}.")

            elif "found" in data and ("order" in data or data.get("action") == "payment_link_unavailable"):
                if data.get("found") and data.get("order"):
                    ord_obj = data["order"]
                    oid = ord_obj.get("order_id")
                    ostatus = ord_obj.get("status")
                    eta = ord_obj.get("eta")
                    amt = ord_obj.get("amount_inr")
                    if language == "hi":
                        parts.append(f"ऑर्डर {oid} की स्थिति {ostatus} है (अनुमानित डिलीवरी: {eta}, राशि: ₹{amt})।")
                    elif language == "mr":
                        parts.append(f"ऑर्डर {oid} ची स्थिती {ostatus} आहे (अंदाजे डिलिव्हरी: {eta}, रक्कम: ₹{amt}).")
                    else:
                        parts.append(f"Order {oid} is currently {ostatus} (ETA: {eta}, amount: ₹{amt}).")
                else:
                    if language == "hi":
                        parts.append("इस नंबर पर कोई संबंधित ऑर्डर या लंबित भुगतान नहीं मिला।")
                    elif language == "mr":
                        parts.append("या नंबरवर कोणताही संबंधित ऑर्डर किंवा प्रलंबित पेमेंट आढळले नाही.")
                    else:
                        parts.append("No matching order or open quotation was found for this phone number.")

            elif data.get("payment_url"):
                url = data["payment_url"]
                amt = data.get("amount_inr")
                ref = data.get("reference_id")
                if language == "hi":
                    parts.append(f"संदर्भ {ref} के लिए ₹{amt} का भुगतान लिंक: {url}")
                elif language == "mr":
                    parts.append(f"संदर्भ {ref} साठी ₹{amt} चा पेमेंट लिंक: {url}")
                else:
                    parts.append(f"Payment link for {ref} (₹{amt}): {url}")

        _append_action_text(action_data)
        secondary_data = action_data.get("secondary_action_result")
        if isinstance(secondary_data, dict) and secondary_data:
            _append_action_text(secondary_data)

        if escalated:
            parts.append(escalation_notice)

        if not parts:
            if language == "hi":
                parts.append("संपर्क करने के लिए धन्यवाद! कृपया बताएं कि हम आपकी किस प्रकार सहायता कर सकते हैं।")
            elif language == "hi_latn":
                parts.append("Sampark karne ke liye dhanyavaad! Kripya batayein hum aapki kaise madad kar sakte hain.")
            elif language == "mr":
                parts.append("संपर्क साधल्याबद्दल धन्यवाद! आम्ही तुम्हाला कशी मदत करू शकतो ते सांगा.")
            elif language == "mr_latn":
                parts.append("Sampark sadhlyabaddal dhanyavaad! Aamhi tumhala kashi madat karu shakto te sanga.")
            else:
                parts.append("Thank you for reaching out! How can we assist you today?")

        return " ".join(parts)

    def _synthesize_model(self, model_cls: Type[T], depth: int = 0) -> T:
        """Dynamically construct valid field values for an arbitrary Pydantic v2 model."""
        payload: dict[str, Any] = {}
        for field_name, field_info in model_cls.model_fields.items():
            if field_info.default is not PydanticUndefined:
                payload[field_name] = field_info.default
                continue
            if field_info.default_factory is not None:
                payload[field_name] = field_info.default_factory()  # type: ignore[call-arg]
                continue

            payload[field_name] = self._synthesize_value(
                annotation=field_info.annotation,
                field_name=field_name,
                metadata=list(field_info.metadata),
                depth=depth,
            )

        return model_cls.model_validate(payload)

    def _synthesize_value(
        self,
        annotation: Any,
        field_name: str,
        metadata: list[Any],
        depth: int = 0,
    ) -> Any:
        if depth > 5:
            return None

        if annotation is None or annotation is type(None):
            return None

        origin = get_origin(annotation)

        if origin is Annotated:
            args = get_args(annotation)
            inner = args[0]
            extra_meta = [*metadata, *args[1:]]
            return self._synthesize_value(inner, field_name, extra_meta, depth)

        if origin is Union or origin is getattr(types, "UnionType", None):
            non_none = [arg for arg in get_args(annotation) if arg is not type(None)]
            if not non_none:
                return None
            return self._synthesize_value(non_none[0], field_name, metadata, depth)

        if origin is Literal:
            args = get_args(annotation)
            return args[0] if args else "mock"

        if origin is list:
            args = get_args(annotation)
            min_len = self._get_min_length(metadata)
            max_len = self._get_max_length(metadata)
            count = max(1, min_len) if max_len is None else min(max(1, min_len), max_len)
            if not args or count == 0:
                return []
            return [
                self._synthesize_value(args[0], f"{field_name}_item", [], depth + 1)
                for _ in range(count)
            ]

        if origin is set:
            args = get_args(annotation)
            if not args:
                return set()
            max_len = self._get_max_length(metadata)
            if max_len == 0:
                return set()
            return {self._synthesize_value(args[0], f"{field_name}_item", [], depth + 1)}

        if origin is tuple:
            args = get_args(annotation)
            if not args:
                return ()
            if len(args) == 2 and args[1] is Ellipsis:
                return (
                    self._synthesize_value(args[0], f"{field_name}_item", [], depth + 1),
                )
            return tuple(
                self._synthesize_value(arg, f"{field_name}_{idx}", [], depth + 1)
                for idx, arg in enumerate(args)
            )

        if origin is dict:
            args = get_args(annotation)
            if len(args) == 2:
                key_val = self._synthesize_value(args[0], "key", [], depth + 1)
                val_val = self._synthesize_value(args[1], "value", [], depth + 1)
                if key_val is None:
                    key_val = "mock_key"
                return {key_val: val_val}
            return {"mock_key": "mock_value"}

        if isinstance(annotation, type):
            if issubclass(annotation, Enum):
                members = list(annotation)
                if members:
                    return members[0]
            if issubclass(annotation, BaseModel):
                return self._synthesize_model(annotation, depth=depth + 1)
            if annotation is bool:
                return True
            if annotation is int:
                return self._clamp_int(metadata)
            if annotation is float:
                return self._clamp_float(metadata)
            if annotation is Decimal:
                return Decimal(str(self._clamp_float(metadata)))
            if annotation is str:
                return self._build_string(field_name, metadata)
            if issubclass(annotation, datetime):
                return datetime.now(timezone.utc)
            if issubclass(annotation, date):
                return datetime.now(timezone.utc).date()

        if annotation is Any:
            return f"mock_{field_name}"

        return f"mock_{field_name}"

    @staticmethod
    def _get_min_length(metadata: list[Any]) -> int:
        min_len = 0
        for item in metadata:
            val = getattr(item, "min_length", None)
            if isinstance(val, int) and val > min_len:
                min_len = val
        return min_len

    @staticmethod
    def _get_max_length(metadata: list[Any]) -> Optional[int]:
        max_len: Optional[int] = None
        for item in metadata:
            val = getattr(item, "max_length", None)
            if isinstance(val, int):
                max_len = val if max_len is None else min(max_len, val)
        return max_len

    def _build_string(self, field_name: str, metadata: list[Any]) -> str:
        value = f"mock_{field_name}"
        min_len = self._get_min_length(metadata)
        max_len = self._get_max_length(metadata)
        if len(value) < min_len:
            value = value + ("x" * (min_len - len(value)))
        if max_len is not None and len(value) > max_len:
            value = value[:max_len]
        return value

    @staticmethod
    def _clamp_int(metadata: list[Any]) -> int:
        low: Optional[int] = None
        high: Optional[int] = None
        for item in metadata:
            ge = getattr(item, "ge", None)
            gt = getattr(item, "gt", None)
            le = getattr(item, "le", None)
            lt = getattr(item, "lt", None)
            if ge is not None:
                cand = int(ge)
                low = cand if low is None else max(low, cand)
            if gt is not None:
                cand = int(gt) + 1
                low = cand if low is None else max(low, cand)
            if le is not None:
                cand = int(le)
                high = cand if high is None else min(high, cand)
            if lt is not None:
                cand = int(lt) - 1
                high = cand if high is None else min(high, cand)

        val = 1
        if low is not None and val < low:
            val = low
        if high is not None and val > high:
            val = high
        return val

    @staticmethod
    def _clamp_float(metadata: list[Any]) -> float:
        low: Optional[float] = None
        high: Optional[float] = None
        for item in metadata:
            ge = getattr(item, "ge", None)
            gt = getattr(item, "gt", None)
            le = getattr(item, "le", None)
            lt = getattr(item, "lt", None)
            if ge is not None:
                cand = float(ge)
                low = cand if low is None else max(low, cand)
            if gt is not None:
                cand = float(gt) + 0.01
                low = cand if low is None else max(low, cand)
            if le is not None:
                cand = float(le)
                high = cand if high is None else min(high, cand)
            if lt is not None:
                cand = float(lt) - 0.01
                high = cand if high is None else min(high, cand)

        if low is not None and high is not None:
            return round((low + high) / 2.0, 4)
        val = 0.5
        if low is not None and val < low:
            val = low
        if high is not None and val > high:
            val = high
        return val
