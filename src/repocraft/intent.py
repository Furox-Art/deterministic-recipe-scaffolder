"""Turn a free-form request into a validated recipe intent with an AI helper.

The model only proposes a ``{recipe, parameters}`` intent as JSON; it never
writes code or files. The proposal is validated against the recipe catalog
with the same rules as ``repocraft make``, so the deterministic core and its
guarantees are unchanged.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from repocraft.errors import IntentError
from repocraft.recipe import Recipe, resolve_parameters

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
_TIMEOUT_SECONDS = 60
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_MAX_PARSE_ATTEMPTS = 4096
_MAX_NESTING_DEPTH = 512


@dataclass(frozen=True)
class Intent:
    """A validated intent: one recipe and its resolved parameters."""

    recipe: Recipe
    parameters: dict[str, int]


def system_prompt(recipes: Sequence[Recipe]) -> str:
    """Describe the catalog and the strict reply format; deterministic."""
    lines = [
        "You translate free-form snippet requests into a strict JSON intent.",
        "Available recipes:",
    ]
    for recipe in recipes:
        parameters = ", ".join(
            f"{parameter.name} (integer, {parameter.minimum}..{parameter.maximum},"
            f" default {parameter.default})"
            for parameter in recipe.parameters
        )
        lines.append(
            f"- id: {recipe.id} | description: {recipe.description}"
            f" | parameters: {parameters}"
        )
    lines.append(
        'Reply with JSON only: {"recipe": "<id>", "parameters": {"<name>": <integer>}}.'
        " Use the parameter defaults unless the request clearly states other values"
        ' inside the allowed range. If no single recipe fits, reply'
        ' {"recipe": null, "reason": "<short explanation>"}.'
    )
    return "\n".join(lines)


def chat_url(base_url: str) -> str:
    """Return the chat completions URL for an OpenAI-compatible base URL."""
    if base_url.endswith("/chat/completions"):
        return base_url
    return base_url.rstrip("/") + "/chat/completions"


def _nesting_too_deep(value: Any) -> bool:
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, dict):
            children: Any = node.values()
        elif isinstance(node, list):
            children = node
        else:
            continue
        if depth > _MAX_NESTING_DEPTH:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


def parse_intent(content: str) -> dict[str, Any]:
    """Parse the model reply as a JSON object, tolerating markdown fences."""
    try:
        data = json.loads(content)
    except RecursionError as error:
        raise IntentError("the model reply is not valid JSON: nesting too deep") from error
    except ValueError as error:
        if not isinstance(error, json.JSONDecodeError):
            raise IntentError(
                "the model reply is not valid JSON: integer digit limit exceeded"
            ) from error
        # Find the first brace-delimited span that actually parses: a greedy
        # regex would swallow braces mentioned in surrounding prose.
        # raw_decode with an index avoids copying the unbounded suffix per
        # candidate brace (the old slicing was quadratic on brace-dense
        # replies); attempts are capped for the same reason.
        decoder = json.JSONDecoder()
        data = None
        last_error: json.JSONDecodeError | None = None
        last_value_error: ValueError | None = None
        failed_deep = False
        attempts = 0
        for index, char in enumerate(content):
            if char != "{":
                continue
            attempts += 1
            if attempts > _MAX_PARSE_ATTEMPTS:
                break
            try:
                candidate, _end = decoder.raw_decode(content, index)
            except json.JSONDecodeError as error:
                last_error = error
                continue
            except RecursionError:
                failed_deep = True
                continue
            except ValueError as error:
                # e.g. an integer exceeding the digit limit inside one
                # candidate span; keep scanning, but remember the failure so
                # an all-candidates-failed reply reports it instead of a
                # misleading "contains no JSON".
                last_value_error = error
                continue
            # A span starting with "{" decodes to a JSON object by grammar.
            data = candidate
            break
        if data is None:
            if last_error is not None:
                raise IntentError(
                    f"the model reply is not valid JSON: {last_error}") from last_error
            if last_value_error is not None:
                raise IntentError(
                    f"the model reply is not valid JSON: {last_value_error}") from last_value_error
            if failed_deep:
                raise IntentError(
                    "the model reply is not valid JSON: nesting too deep") from None
            raise IntentError("the model reply contains no JSON") from None
    if not isinstance(data, dict):
        raise IntentError("the model reply must be a JSON object")
    if _nesting_too_deep(data):
        raise IntentError("the model reply is not valid JSON: nesting too deep")
    return data


def request_intent(
    request: str,
    recipes: Sequence[Recipe],
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> Intent:
    """Ask the model for an intent and validate it against the catalog."""
    key = api_key or os.environ.get("OPENAI_API_KEY")
    if not key:
        raise IntentError("OPENAI_API_KEY is not set; the ask command needs it")
    url = chat_url(base_url or os.environ.get("OPENAI_BASE_URL") or DEFAULT_BASE_URL)
    chosen_model = model or os.environ.get("REPOCRAFT_MODEL") or DEFAULT_MODEL
    messages = [
        {"role": "system", "content": system_prompt(recipes)},
        {"role": "user", "content": request},
    ]
    payload = post_chat(url=url, api_key=key, model=chosen_model, messages=messages)
    return _validate_intent(parse_intent(chat_content(payload)), recipes)


class _StripAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    """Drop the Authorization header when a redirect changes host.

    The stdlib redirect handler only removes content-* headers, so the
    bearer key would otherwise leak to an unintended redirect target."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            old_host = urllib.parse.urlparse(req.full_url).hostname
            new_host = urllib.parse.urlparse(newurl).hostname
            if old_host != new_host:
                redirected.remove_header("Authorization")
        return redirected


def _open_request(http_request: urllib.request.Request, timeout: float | None = None) -> Any:
    """Open with the auth-stripping redirect handler (test seam)."""
    return urllib.request.build_opener(_StripAuthOnRedirect()).open(
        http_request, timeout=timeout
    )


def post_chat(
    *,
    url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    timeout: float = _TIMEOUT_SECONDS,
) -> Any:
    """POST a chat completion request and return the decoded JSON payload."""
    body = json.dumps(
        {"model": model, "temperature": 0, "messages": messages}
    ).encode("utf-8")
    http_request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    deadline = time.monotonic() + timeout
    try:
        with _open_request(http_request, timeout=timeout) as response:
            chunks: list[bytes] = []
            total = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise IntentError(
                        f"the endpoint response timed out after {timeout:g} seconds")
                raw = getattr(getattr(response, "fp", None), "raw", None)
                sock = getattr(raw, "_sock", None)
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.settimeout(remaining)
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_RESPONSE_BYTES:
                    raise IntentError(
                        f"the endpoint response exceeds {_MAX_RESPONSE_BYTES} bytes")
                chunks.append(chunk)
            parsed = json.loads(b"".join(chunks).decode("utf-8"))
            if _nesting_too_deep(parsed):
                raise IntentError("the endpoint returned invalid JSON: nesting too deep")
            return parsed
    except IntentError:
        raise
    except urllib.error.HTTPError as error:
        detail = ""
        with contextlib.suppress(Exception):
            detail = error.read(8192).decode("utf-8", "replace")[:200]
        raise IntentError(f"the endpoint returned HTTP {error.code}: {detail}") from error
    except UnicodeDecodeError as error:
        raise IntentError(f"the endpoint returned invalid UTF-8: {error}") from error
    except RecursionError as error:
        raise IntentError("the endpoint returned invalid JSON: nesting too deep") from error
    except json.JSONDecodeError as error:
        raise IntentError(f"the endpoint returned invalid JSON: {error}") from error
    except ValueError as error:
        raise IntentError(f"the endpoint returned invalid JSON: {error}") from error
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException) as error:
        raise IntentError(f"cannot reach the endpoint: {error}") from error


def chat_content(payload: Any) -> str:
    """Return the text content of a chat completion response payload."""
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as error:
        raise IntentError("unexpected response shape from the endpoint") from error
    if not isinstance(content, str):
        raise IntentError("the endpoint returned no text content")
    return content


def _validate_intent(data: dict[str, Any], recipes: Sequence[Recipe]) -> Intent:
    recipe_id = data.get("recipe")
    if recipe_id is None:
        reason = data.get("reason")
        explanation = reason if isinstance(reason, str) and reason else "no reason given"
        raise IntentError(f"the model rejected the request: {explanation}")
    if not isinstance(recipe_id, str):
        raise IntentError("the intent recipe must be a string or null")
    recipe = next((entry for entry in recipes if entry.id == recipe_id), None)
    if recipe is None:
        raise IntentError(f"the model chose unknown recipe {recipe_id!r}")
    raw_parameters = data.get("parameters", {})
    if not isinstance(raw_parameters, dict):
        raise IntentError("the intent parameters must be a mapping")
    overrides: dict[str, str] = {}
    for name, value in raw_parameters.items():
        if isinstance(value, bool) or not isinstance(value, int):
            raise IntentError("the intent parameters must map names to integers")
        overrides[name] = str(value)
    return Intent(recipe=recipe, parameters=resolve_parameters(recipe, overrides))
