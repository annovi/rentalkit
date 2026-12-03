"""A language model served on this machine or on the home network.

Talks to any server with the OpenAI-compatible chat and embeddings endpoints that local
runners offer (Ollama, LM Studio, llama.cpp, vLLM). What is sent never leaves that
server. Prompts, pictures and answers are never logged.
"""

from __future__ import annotations

import base64
import re
from typing import Any

import httpx

from ..errors import RentalkitError

TEMPERATURE = 0.3
# A reading of a sheet is a copy of what is written on it: nothing is to be varied.
READING_TEMPERATURE = 0
_THINKING = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.DOTALL | re.IGNORECASE)


def _request(method: str, url: str, *, timeout: float, json: Any = None) -> Any:
    try:
        response = httpx.request(method, url, json=json, timeout=timeout)
    except httpx.TimeoutException as exc:
        raise RentalkitError(
            f"the local model server at {url} did not answer within {timeout:.0f} s"
        ) from exc
    except httpx.HTTPError as exc:
        raise RentalkitError(
            f"cannot reach the local model server at {url} ({type(exc).__name__}): "
            "is it running?"
        ) from exc
    if response.status_code == 404:
        raise RentalkitError(
            f"the local model server answered 404 for {url}: the model is not installed "
            "there, or base_url is wrong (it usually ends in /v1)"
        )
    if response.status_code >= 400:
        raise RentalkitError(f"the local model server answered HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError as exc:
        raise RentalkitError("the local model server did not answer with JSON") from exc


def clean(text: str) -> str:
    """The reply without the reasoning some local models print before it."""
    return _THINKING.sub("", text).strip()


def _answer(base_url: str, model: str, system: str, content: Any, *, temperature: float,
            timeout: float) -> str:
    """One answer of `model` to a system prompt and the content of one user message."""
    body = _request("POST", f"{base_url}/chat/completions", timeout=timeout, json={
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": content}],
        "temperature": temperature,
        "stream": False,
    })
    try:
        text = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RentalkitError("the local model server returned an unexpected answer") from exc
    text = clean(text or "") if isinstance(text, str) else ""
    if not text:
        raise RentalkitError("the local model returned no text")
    return text


def chat(base_url: str, model: str, system: str, user: str, *, timeout: float) -> str:
    """One answer of `model` to a system prompt and a user message."""
    return _answer(base_url, model, system, user, temperature=TEMPERATURE, timeout=timeout)


def read_picture(base_url: str, model: str, system: str, user: str, jpeg: bytes, *,
                 timeout: float) -> str:
    """One answer of `model` to a system prompt and a user message that shows a picture.

    The picture is an `image_url` part of the user message, written as a data URL: it
    travels inside the request, and the server is given no link to fetch.
    """
    picture = "data:image/jpeg;base64," + base64.standard_b64encode(jpeg).decode("ascii")
    content = [{"type": "text", "text": user},
               {"type": "image_url", "image_url": {"url": picture}}]
    return _answer(base_url, model, system, content, temperature=READING_TEMPERATURE,
                   timeout=timeout)


def embed(base_url: str, model: str, texts: list[str], *, timeout: float) -> list[list[float]]:
    """One vector per text, in the order given."""
    body = _request("POST", f"{base_url}/embeddings", timeout=timeout,
                    json={"model": model, "input": texts})
    try:
        rows = sorted(body["data"], key=lambda row: row.get("index", 0))
        return [[float(value) for value in row["embedding"]] for row in rows]
    except (KeyError, TypeError, ValueError) as exc:
        raise RentalkitError("the embeddings server returned an unexpected answer") from exc


def models(base_url: str, *, timeout: float = 5) -> list[str]:
    """Names of the models the server offers."""
    body = _request("GET", f"{base_url}/models", timeout=timeout)
    try:
        return sorted(str(row["id"]) for row in body["data"])
    except (KeyError, TypeError) as exc:
        raise RentalkitError("the local model server returned an unexpected answer") from exc
