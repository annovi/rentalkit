"""Claude through the Anthropic API, with the official SDK.

Using this provider sends the prompt (the conversation, the house information and the
past answers used as examples) to Anthropic. It is off unless chosen in the config.
With `reader = "assistant"` under `[cleaning]` it also sends a picture of a cleaner's
statement that the owner hands in to be read (`read_picture`), and no other picture.
Prompts, pictures and answers are never logged.
"""

from __future__ import annotations

import base64
import logging
import re
from typing import Any

import anthropic

from ..errors import RentalkitError

# With ANTHROPIC_LOG=debug in the environment the SDK sets its loggers to write every
# request as it goes out: the prompt and the picture with it. What a request holds is
# never logged here, whatever the environment says, so both loggers are set back to
# warnings as soon as the SDK is loaded. They are its own, and nothing else writes to them.
for _name in ("anthropic", "httpx2"):
    logging.getLogger(_name).setLevel(logging.WARNING)

DEFAULT_MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000
# When the model declines a request for policy reasons, the API re-runs it on the model
# Anthropic recommends for that case, inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
_NO_FALLBACK = ("claude-haiku",)  # model families without a server-side fallback


def make_client(api_key: str | None, *, timeout: float) -> anthropic.Anthropic:
    """A client with the key from rentalkit's secret store, or else the SDK's own lookup
    (the ANTHROPIC_API_KEY environment variable, or credentials it finds on the machine).
    A draft of a reply may be asked for that way; a picture is not: `picture_reader`
    refuses without the stored key before this is called."""
    try:
        if api_key:
            return anthropic.Anthropic(api_key=api_key, timeout=timeout)
        return anthropic.Anthropic(timeout=timeout)
    except anthropic.AnthropicError as exc:
        raise _failure(exc, "") from exc


def uses_fallback(model: str) -> bool:
    return not model.startswith(_NO_FALLBACK)


#: A run of letters and digits this long is no word of a sentence: it is encoded data.
_ENCODED = re.compile(r"[A-Za-z0-9+/=_-]{40,}")
MAX_REFUSAL_LENGTH = 200


def _short(message: str) -> str:
    """What the API says about a request it refuses, as a piece that can be shown: on
    one line, without anything that looks like encoded data, and cut. The service words
    that text, and it may repeat what it was sent, which can be the start of a picture."""
    text = _ENCODED.sub("...", " ".join(str(message).split()))
    return text if len(text) <= MAX_REFUSAL_LENGTH else text[:MAX_REFUSAL_LENGTH] + "..."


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
        return RentalkitError("the Anthropic API refused the request "
                              f"({type(exc).__name__}): {_short(exc.message)}")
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
    if isinstance(exc, anthropic.AnthropicError):
        # Not an answer of the API: the SDK failed on its own, for instance with
        # credentials it found on this machine when no key is stored.
        return RentalkitError(
            f"the Anthropic client failed before the API answered ({type(exc).__name__}): "
            "store a key with `rentalkit assistant setup`")
    raise exc


def _ask(client: Any, model: str, system: str, content: Any, *, effort: str,
         declined: str, cut_off: str) -> str:
    """One answer of `model` to a system prompt and the content of one user message.
    `declined` and `cut_off` say what happened when the model declines or its answer is
    cut off: an answer of that kind is never taken."""
    request: dict[str, Any] = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": system,
        "messages": [{"role": "user", "content": content}],
        "output_config": {"effort": effort},
    }
    try:
        if uses_fallback(model):
            response = client.beta.messages.create(
                betas=[FALLBACK_BETA], fallbacks="default", **request)
        else:
            response = client.messages.create(**request)
    except (anthropic.AnthropicError, TypeError) as exc:
        raise _failure(exc, model) from exc
    if response.stop_reason == "refusal":
        raise RentalkitError(declined)
    if response.stop_reason == "max_tokens":
        raise RentalkitError(cut_off)
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    if not text:
        raise RentalkitError("the model returned no text")
    return text


def generate(client: Any, model: str, system: str, user: str, *, effort: str) -> str:
    """One answer of `model` to a system prompt and a user message."""
    return _ask(client, model, system, user, effort=effort,
                declined="the model declined to draft this reply: write it yourself",
                cut_off="the draft was cut off before it was complete: try again")


def read_picture(client: Any, model: str, system: str, user: str, jpeg: bytes, *,
                 effort: str) -> str:
    """One answer of `model` to a system prompt and a user message that shows a picture.

    The picture is an image block of the user message, before the text that asks about
    it. It travels inside the request, as the JPEG bytes it is given: no link is sent,
    and nothing is uploaded beforehand. The request is made once: the SDK would send it
    again by itself after a failure or a time-out, up to three times in all, and a
    picture is said to go out in one request.
    """
    content = [
        {"type": "image",
         "source": {"type": "base64", "media_type": "image/jpeg",
                    "data": base64.standard_b64encode(jpeg).decode("ascii")}},
        {"type": "text", "text": user},
    ]
    return _ask(client.with_options(max_retries=0), model, system, content, effort=effort,
                declined="the model declined to read this picture: type the lines instead",
                cut_off="the model's answer was cut off before it was complete: try again, "
                        "or type the lines instead")


def check(client: Any, model: str) -> str:
    """Ask the API about the model: proves the key works and the model exists. Free."""
    try:
        info = client.models.retrieve(model)
    except (anthropic.AnthropicError, TypeError) as exc:
        raise _failure(exc, model) from exc
    return str(getattr(info, "display_name", "") or model)
