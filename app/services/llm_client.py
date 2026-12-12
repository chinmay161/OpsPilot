"""Provider-agnostic LiteLLM client with ordered model failover and mock support."""

from __future__ import annotations

import asyncio
import atexit
import inspect
import json
import logging
import re
import types
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import (
    Annotated,
    Any,
    Literal,
    Optional,
    Type,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

import litellm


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


class LLMClient:
    """Wrapper over ``litellm.completion`` with ordered failover and mock mode."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self.last_model_used: Optional[str] = None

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
        return text

    def complete_text(self, system_prompt: str, user_prompt: str) -> str:
        """Generate a plain-text completion, failing over across configured models."""
        if self.settings.LLM_MODE == "mock":
            self.last_model_used = "mock"
            snippet = " ".join(user_prompt.strip().split())[:120]
            if snippet:
                return f"[MOCK LLM RESPONSE] Acknowledged request: {snippet}"
            return "[MOCK LLM RESPONSE] Request acknowledged."

        models = self.settings.llm_models_list
        if not models:
            raise RuntimeError("No LLM models configured in LLM_MODELS")

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        errors: list[str] = []
        for model in models:
            try:
                response = litellm.completion(model=model, messages=messages)
                content = self._extract_content(response)
                self.last_model_used = model
                logger.info("LLM complete_text succeeded with model=%s", model)
                return content
            except Exception as exc:
                logger.warning("LLM complete_text failed for model=%s: %s", model, exc)
                errors.append(f"{model}: {exc}")

        raise RuntimeError(
            f"All configured LLM models failed for complete_text: {'; '.join(errors)}"
        )

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        response_model: Type[T],
    ) -> T:
        """Generate structured JSON validated against ``response_model`` with failover."""
        if self.settings.LLM_MODE == "mock":
            self.last_model_used = "mock"
            return self._build_mock_model(user_prompt, response_model)

        models = self.settings.llm_models_list
        if not models:
            raise RuntimeError("No LLM models configured in LLM_MODELS")

        schema_json = json.dumps(response_model.model_json_schema(), ensure_ascii=False)
        augmented_system = (
            f"{system_prompt}\n\n"
            "Respond ONLY with valid JSON conforming to this JSON Schema "
            f"(no extra commentary):\n{schema_json}"
        ).strip()

        errors: list[str] = []
        for model in models:
            attempt_messages: list[dict[str, str]] = [
                {"role": "system", "content": augmented_system},
                {"role": "user", "content": user_prompt},
            ]

            for attempt in range(2):
                try:
                    response = litellm.completion(
                        model=model,
                        messages=attempt_messages,
                    )
                except Exception as exc:
                    logger.warning(
                        "LLM provider error on model=%s (attempt %d): %s",
                        model,
                        attempt + 1,
                        exc,
                    )
                    errors.append(f"{model}: {exc}")
                    break

                raw_content = ""
                try:
                    raw_content = self._extract_content(response)
                    cleaned = self._strip_code_fences(raw_content)
                    parsed = response_model.model_validate_json(cleaned)
                    self.last_model_used = model
                    logger.info(
                        "LLM complete_json succeeded with model=%s (attempt %d)",
                        model,
                        attempt + 1,
                    )
                    return parsed
                except (ValidationError, json.JSONDecodeError, ValueError) as exc:
                    logger.warning(
                        "LLM JSON validation failed on model=%s (attempt %d): %s",
                        model,
                        attempt + 1,
                        exc,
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
                    errors.append(f"{model}: {exc}")

        raise RuntimeError(
            f"All configured LLM models failed for complete_json: {'; '.join(errors)}"
        )

    def _build_mock_model(self, user_prompt: str, response_model: Type[T]) -> T:
        """Return a deterministic valid instance of ``response_model`` without network calls."""
        if response_model is QualificationResult:
            return self._mock_qualification_result(user_prompt)  # type: ignore[return-value]
        if response_model is ConversationSummary:
            return self._mock_conversation_summary(user_prompt)  # type: ignore[return-value]
        return self._synthesize_model(response_model)

    @staticmethod
    def _infer_language(text: str) -> str:
        if any("\u0900" <= ch <= "\u097f" for ch in text):
            if any(word in text for word in ("आहे", "माहिती", "कृपया", "पुणे")):
                return "mr"
            return "hi"
        return "en"

    @staticmethod
    def _infer_intent(text: str) -> Intent:
        lower = text.lower()
        if any(kw in lower for kw in ("bulk", "wholesale", "units", "chairs", "desks")):
            return Intent.BULK_PURCHASE
        if any(kw in lower for kw in ("discount", "less", "offer", "bargain", "deal")):
            return Intent.DISCOUNT_REQUEST
        if any(kw in lower for kw in ("appointment", "visit", "showroom", "slot", "book")):
            return Intent.APPOINTMENT_BOOKING
        if any(kw in lower for kw in ("order", "track", "status", "delivery", "eta")):
            return Intent.ORDER_STATUS
        if any(kw in lower for kw in ("payment", "upi", "pay", "invoice", "link")):
            return Intent.PAYMENT_ENQUIRY
        if any(kw in lower for kw in ("stock", "available", "availability", "inventory")):
            return Intent.INVENTORY_ENQUIRY
        if any(kw in lower for kw in ("complaint", "support", "issue", "damaged", "help")):
            return Intent.GENERAL_SUPPORT
        return Intent.PRODUCT_ENQUIRY

    def _mock_qualification_result(self, user_prompt: str) -> QualificationResult:
        lower = user_prompt.lower()
        intent = self._infer_intent(user_prompt)
        language = self._infer_language(user_prompt)
        needs_escalation = any(
            kw in lower for kw in ("urgent", "manager", "human", "escalate", "complaint")
        )
        priority = (
            Priority.HIGH
            if needs_escalation or intent == Intent.BULK_PURCHASE
            else Priority.MEDIUM
        )
        lead_score = 80 if intent == Intent.BULK_PURCHASE else 65

        return QualificationResult(
            language=language,
            intent=intent,
            secondary_intents=[],
            extracted_entities={"source": "mock"},
            budget_inr=100000 if intent == Intent.BULK_PURCHASE else None,
            priority=priority,
            confidence=0.88,
            lead_score=lead_score,
            next_best_action=f"handle_{intent.value.lower()}",
            needs_escalation=needs_escalation,
            escalation_reason=(
                "Customer requested urgent or human assistance"
                if needs_escalation
                else None
            ),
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
