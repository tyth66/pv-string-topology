"""Build the single ChatLiteLLM model shared by the lead and all subagents."""

from __future__ import annotations

from typing import Any

from langchain_litellm import ChatLiteLLM

from .settings import AgentSettings


def _known_providers() -> set[str]:
    """Return LiteLLM's built-in provider names without requiring a network call."""
    try:
        import litellm
    except ImportError:
        return set()
    providers: set[str] = set()
    for entry in getattr(litellm, "provider_list", ()):
        value = getattr(entry, "value", entry)
        if isinstance(value, str):
            providers.add(value.lower())
    return providers


def _custom_provider(settings: AgentSettings, model: str) -> str | None:
    """Route OpenAI-compatible endpoints explicitly unless the model names a provider."""
    if settings.vlm_provider:
        return settings.vlm_provider.strip() or None
    prefix, separator, _ = model.partition("/")
    if separator and prefix.lower() in _known_providers():
        return None
    # LiteLLM rejects bare third-party model names without a provider.  The
    # configured PV_VLM_BASE_URL is an OpenAI-compatible endpoint by contract.
    return "openai"


def model_parameters(settings: AgentSettings) -> dict[str, Any]:
    """Return the non-secret and secret-aware keyword arguments for ChatLiteLLM.

    Callers must not log the result because it contains the API key when set.
    """
    model = settings.vlm_model.strip()
    base_url = settings.vlm_base_url.strip().rstrip("/")
    if not model:
        raise ValueError("PV_VLM_MODEL must not be empty")
    if not base_url:
        raise ValueError("PV_VLM_BASE_URL must not be empty")

    parameters: dict[str, Any] = {
        "model": model,
        "api_base": base_url,
        "max_tokens": settings.vlm_max_tokens,
        "request_timeout": settings.vlm_timeout,
        # ChatLiteLLM passes max_retries to stop_after_attempt, so 1 is a single
        # attempt. LiteLLM/OpenAI retries stay off; ModelRetryMiddleware owns them.
        "max_retries": 1,
        "model_kwargs": {"num_retries": 0},
        "use_responses_api": False,
    }
    if settings.vlm_api_key is not None:
        api_key = settings.vlm_api_key.get_secret_value().strip()
        if api_key:
            parameters["api_key"] = api_key
    provider = _custom_provider(settings, model)
    if provider:
        parameters["custom_llm_provider"] = provider
    if settings.vlm_temperature is not None:
        parameters["temperature"] = settings.vlm_temperature
    return parameters


def build_model(settings: AgentSettings) -> ChatLiteLLM:
    """Construct the shared multimodal model from the existing ``PV_VLM_*`` fields.

    Images reach this model as LangChain content blocks.  ``ChatLiteLLM``
    converts hydrated image blocks into OpenAI-compatible data URLs; Deep
    Agents offloads the bytes from checkpoints before that hydration happens.
    """
    return ChatLiteLLM(**model_parameters(settings))
