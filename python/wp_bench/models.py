"""Model interface leveraging LiteLLM providers.

Model calls are wrapped in a bounded, configurable retry policy
(tenacity, exponential backoff with jitter). Only transient provider
failures are retried — rate limits, timeouts, connection drops, and
5xx/internal errors. Deterministic request errors (bad model name, bad
API key, context overflow, malformed request) fail fast so systemic
problems are not hidden behind retries.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import litellm
from litellm import completion, completion_cost
from litellm.exceptions import (
    APIConnectionError,
    BadRequestError,
    InternalServerError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout,
)
from litellm.utils import ModelResponse
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception,
    stop_after_attempt,
    wait_random_exponential,
)

from .config import ModelConfig

#: Exception types that indicate a transient provider problem.
_TRANSIENT_ERRORS: tuple[type[Exception], ...] = (
    RateLimitError,
    Timeout,
    APIConnectionError,
    InternalServerError,
    ServiceUnavailableError,
)


@dataclass
class ModelGeneration:
    """A completion plus the call metadata needed for audit and reporting."""

    text: str
    raw_response: ModelResponse | None
    retry_count: int
    latency_ms: float
    provider_response_id: str | None
    #: True when this call went out without ``temperature`` because the
    #: model rejects it (see ``_is_unsupported_temperature_error``).
    temperature_fallback: bool = False
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: float | None = None

    def usage_dict(self) -> dict[str, Any]:
        """Usage object in the canonical result-record shape."""
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "latency_ms": round(self.latency_ms, 1),
        }


class ModelInterface:
    """Thin wrapper over LiteLLM to keep prompts consistent."""

    def __init__(self, config: ModelConfig, system_prompt: str | None = None):
        self.config = config
        #: Variant state (e.g. injected skill content), deliberately not part
        #: of ModelConfig so it never lands in serialized model config blocks.
        self.system_prompt = system_prompt
        #: Set once the provider rejects ``temperature`` for this model, so
        #: later calls skip it instead of failing first every time.
        self._omit_temperature = False

    def generate(self, prompt: str) -> str:
        """Generate a completion for the given prompt (text only).

        Compatibility wrapper over generate_with_metadata().
        """
        return self.generate_with_metadata(prompt).text

    def generate_with_metadata(self, prompt: str) -> ModelGeneration:
        """Generate a completion with retry, latency, and call metadata.

        Transient provider errors (rate limit, timeout, connection, 5xx)
        are retried up to ``config.max_retries`` additional attempts with
        exponential backoff and jitter. Non-retryable errors propagate
        immediately, preserving the original exception for the caller.

        Latency covers all attempts, including backoff waits, because that
        is the wall-clock cost of obtaining the completion.
        """
        kwargs = self._completion_kwargs(prompt)
        started = time.perf_counter()
        attempt_count = 0
        temperature_fallback = self._omit_temperature

        def _should_retry(error: BaseException) -> bool:
            if not self._retry_enabled_for(error):
                return False
            return isinstance(error, _TRANSIENT_ERRORS)

        def _before(retry_state: RetryCallState) -> None:
            nonlocal attempt_count
            attempt_count = retry_state.attempt_number

        response: ModelResponse | None = None
        for attempt in Retrying(
            stop=stop_after_attempt(self.config.max_retries + 1),
            wait=wait_random_exponential(
                multiplier=self.config.retry_min_seconds,
                max=self.config.retry_max_seconds,
            ),
            retry=retry_if_exception(_should_retry),
            before=_before,
            reraise=True,
        ):
            with attempt:
                try:
                    response = completion(**kwargs)
                except BadRequestError as error:
                    # Deterministic error, except a model that rejects
                    # temperature, which is fixable by dropping the
                    # parameter. That fallback is intentional behavior,
                    # not a retry, and is flagged separately.
                    if not _is_unsupported_temperature_error(error) or "temperature" not in kwargs:
                        raise
                    kwargs.pop("temperature")
                    self._omit_temperature = True
                    temperature_fallback = True
                    response = completion(**kwargs)

        assert response is not None  # Retrying(reraise=True) raises otherwise
        latency_ms = (time.perf_counter() - started) * 1000
        choice = response.choices[0]
        usage = _extract_usage(response)
        return ModelGeneration(
            # Providers can return None content (safety block, thinking-only
            # response, truncation). That is a model output, not a harness
            # fault: normalize to "" so it grades as an empty answer.
            text=choice.message["content"] or "",  # type: ignore[union-attr, index]
            raw_response=response,
            retry_count=attempt_count - 1,
            latency_ms=latency_ms,
            provider_response_id=getattr(response, "id", None),
            temperature_fallback=temperature_fallback,
            prompt_tokens=usage["prompt_tokens"],
            completion_tokens=usage["completion_tokens"],
            total_tokens=usage["total_tokens"],
            cost_usd=_estimate_cost_safe(response, model=self.config.name),
        )

    def _retry_enabled_for(self, error: BaseException) -> bool:
        """Apply per-category retry switches from config."""
        if isinstance(error, RateLimitError):
            return self.config.retry_on_rate_limit
        if isinstance(error, Timeout):
            return self.config.retry_on_timeout
        return True

    @staticmethod
    def estimate_cost(response: ModelResponse) -> float:
        base_model = _resolve_model_cost_alias(response)
        if base_model is not None:
            return completion_cost(response, base_model=base_model)
        return completion_cost(response)

    def _completion_kwargs(self, prompt: str) -> dict[str, Any]:
        messages: list[dict[str, str]] = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.append({"role": "user", "content": prompt})
        kwargs: dict[str, Any] = {
            "model": self.config.name,
            "messages": messages,
            "max_tokens": self.config.max_tokens,
            "top_p": self.config.top_p,
            "timeout": self.config.request_timeout,
        }
        if not self._omit_temperature:
            kwargs["temperature"] = self.config.temperature
        return kwargs


def _is_unsupported_temperature_error(error: BadRequestError) -> bool:
    # Anthropic's API says the parameter is deprecated. LiteLLM rejects it
    # client-side with an UnsupportedParamsError for newer Anthropic models
    # ("does not support temperature=0") and for gpt-5 / o-series models
    # ("don't support temperature=0").
    message = str(error)
    return "`temperature` is deprecated" in message or "support temperature=" in message


def _extract_usage(response: Any) -> dict[str, int | None]:
    """Read token usage defensively; providers may omit any field."""
    usage = getattr(response, "usage", None)
    if usage is None and isinstance(response, dict):
        usage = response.get("usage")

    def _read(field: str) -> int | None:
        if usage is None:
            return None
        value = getattr(usage, field, None)
        if value is None and isinstance(usage, dict):
            value = usage.get(field)
        return int(value) if isinstance(value, (int, float)) else None

    return {
        "prompt_tokens": _read("prompt_tokens"),
        "completion_tokens": _read("completion_tokens"),
        "total_tokens": _read("total_tokens"),
    }


def _resolve_model_cost_alias(
    response: Any,
    configured_model: str | None = None,
) -> str | None:
    """Resolve LiteLLM ``model_cost`` ``alias_of`` entries to their target key.

    LiteLLM's pricing map contains alias entries (for example,
    ``{"gemini/gemini-4-helium": {"alias_of": "gemini/gemini-helium"}}``)
    without inline token rates. Because ``completion_cost()`` does not follow
    ``alias_of``, it silently returns ``0.0`` unless the resolved target is
    supplied via ``base_model``.
    """
    model_cost = getattr(litellm, "model_cost", None)
    if not isinstance(model_cost, dict):
        return None

    response_model = (
        response.get("model")
        if isinstance(response, dict)
        else getattr(response, "model", None)
    )
    hidden_params = getattr(response, "_hidden_params", None)
    provider = (
        hidden_params.get("custom_llm_provider")
        if isinstance(hidden_params, dict)
        else None
    )

    candidates: list[str] = []
    if isinstance(response_model, str) and response_model:
        candidates.append(response_model)
        if isinstance(provider, str) and provider and "/" not in response_model:
            candidates.append(f"{provider}/{response_model}")
    if isinstance(configured_model, str) and configured_model:
        candidates.append(configured_model)

    for candidate in candidates:
        entry = model_cost.get(candidate)
        if not isinstance(entry, dict):
            continue
        if not isinstance(entry.get("alias_of"), str):
            # Directly priced entry; do not override with a fallback candidate.
            return None
        current = candidate
        seen: set[str] = set()
        while current not in seen:
            seen.add(current)
            current_entry = model_cost.get(current)
            if not isinstance(current_entry, dict):
                break
            target = current_entry.get("alias_of")
            if isinstance(target, str) and target:
                current = target
            else:
                return current
        return None
    return None


def _estimate_cost_safe(response: Any, model: str | None = None) -> float | None:
    """Best-effort cost estimate via LiteLLM; None when unpriceable.

    Cost is an estimate, not billing truth: unknown models, custom
    endpoints, and local providers have no pricing data, and estimation
    failures must never abort a benchmark run.
    """
    try:
        base_model = _resolve_model_cost_alias(response, configured_model=model)
        if base_model is not None:
            cost = completion_cost(response, base_model=base_model)
        else:
            cost = completion_cost(response)
    except Exception:  # noqa: BLE001 -- best-effort estimate over arbitrary providers
        return None
    return float(cost) if isinstance(cost, (int, float)) else None
