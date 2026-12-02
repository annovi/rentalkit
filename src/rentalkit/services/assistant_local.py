"""A language model served on this machine or on the home network.

Talks to any server with the OpenAI-compatible chat and embeddings endpoints that local
runners offer (Ollama, LM Studio, llama.cpp, vLLM). The text never leaves that server.
Prompts and answers are never logged.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from ..errors import RentalkitError

TEMPERATURE = 0.3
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


def chat(base_url: str, model: str, system: str, user: str, *, timeout: float) -> str:
    """One answer of `model` to a system prompt and a user message."""
    body = _request("POST", f"{base_url}/chat/completions", timeout=timeout, json={
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": TEMPERATURE,
        "stream": False,
    })
    try:
        text = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RentalkitError("the local model server returned an unexpected answer") from exc
    text = clean(text or "")
    if not text:
        raise RentalkitError("the local model returned no text")
    return text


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
