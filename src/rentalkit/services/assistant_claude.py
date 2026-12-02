"""Claude through the Anthropic API, with the official SDK.

Using this provider sends the prompt (the conversation, the house information and the
past answers used as examples) to Anthropic. It is off unless chosen in the config.
Prompts and answers are never logged.
"""

from __future__ import annotations

from typing import Any

import anthropic

from ..errors import RentalkitError

DEFAULT_MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000
# When the model declines a request for policy reasons, the API re-runs it on the model
# Anthropic recommends for that case, inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
_NO_FALLBACK = ("claude-haiku",)  # model families without a server-side fallback


def make_client(api_key: str | None, *, timeout: float) -> anthropic.Anthropic:
    """A client with the key from rentalkit's secret store, or else the SDK's own lookup
    (the ANTHROPIC_API_KEY environment variable)."""
    if api_key:
        return anthropic.Anthropic(api_key=api_key, timeout=timeout)
    return anthropic.Anthropic(timeout=timeout)


def uses_fallback(model: str) -> bool:
    return not model.startswith(_NO_FALLBACK)


def _failure(exc: Exception, model: str) -> RentalkitError:
    """An SDK error as a one-line message. The most specific classes come first."""
    if isinstance(exc, anthropic.AuthenticationError):
        return RentalkitError("the Anthropic API key was rejected: run "
                              "`rentalkit assistant setup` with a valid key")
    if isinstance(exc, anthropic.PermissionDeniedError):
        return RentalkitError(f"this Anthropic API key may not use the model {model}")
    if isinstance(exc, anthropic.NotFoundError):
        return RentalkitError(f"the Anthropic API does not know the model {model!r}: "
                              "check [assistant] model in the config")
    if isinstance(exc, anthropic.RateLimitError):
        return RentalkitError("the Anthropic API is rate limiting this key: "
                              "try again in a minute")
    if isinstance(exc, anthropic.BadRequestError):
        return RentalkitError(f"the Anthropic API refused the request: {exc.message}")
    if isinstance(exc, anthropic.APIStatusError):
        return RentalkitError(f"the Anthropic API answered HTTP {exc.status_code}: "
                              "try again later")
    if isinstance(exc, anthropic.APITimeoutError):
        return RentalkitError("the Anthropic API did not answer in time: try again")
    if isinstance(exc, anthropic.APIConnectionError):
        return RentalkitError("cannot reach the Anthropic API: check the network")
    if isinstance(exc, anthropic.APIError):
        return RentalkitError(f"the Anthropic API call failed ({type(exc).__name__})")
    if isinstance(exc, TypeError) and "authentication method" in str(exc):
        return RentalkitError("no Anthropic API key is stored: run `rentalkit assistant setup`")
    raise exc


def generate(client: Any, model: str, system: str, user: str, *, effort: str) -> str:
    """One answer of `model` to a system prompt and a user message."""
    request: dict[str, Any] = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": system,
        "messages": [{"role": "user", "content": user}],
        "output_config": {"effort": effort},
    }
    try:
        if uses_fallback(model):
            response = client.beta.messages.create(
                betas=[FALLBACK_BETA], fallbacks="default", **request)
        else:
            response = client.messages.create(**request)
    except (anthropic.APIError, TypeError) as exc:
        raise _failure(exc, model) from exc
    if response.stop_reason == "refusal":
        raise RentalkitError("the model declined to draft this reply: write it yourself")
    if response.stop_reason == "max_tokens":
        raise RentalkitError("the draft was cut off before it was complete: try again")
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    if not text:
        raise RentalkitError("the model returned no text")
    return text


def check(client: Any, model: str) -> str:
    """Ask the API about the model: proves the key works and the model exists. Free."""
    try:
        info = client.models.retrieve(model)
    except (anthropic.APIError, TypeError) as exc:
        raise _failure(exc, model) from exc
    return str(getattr(info, "display_name", "") or model)
