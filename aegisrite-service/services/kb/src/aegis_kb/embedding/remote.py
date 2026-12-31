"""Helpers shared by the HTTP embedders (openai, cohere, ollama): the ``*_OPTIONS`` JSON and the credential header.

``AEGIS_KB_EMBED_OPTIONS`` is a JSON object. Keys without a leading underscore are merged into the request body.
Keys that start with an underscore configure the client and are never sent to the server:

``_params``
    URL query parameters added to every request (Azure OpenAI wants ``{"api-version": "2024-02-01"}``).
``_auth_header``
    The header that carries the API key. The default is ``Authorization`` with a ``Bearer `` prefix; any other name
    carries the bare key (Azure OpenAI uses ``api-key``).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from aegis_kb.config import ENV_PREFIX
from aegis_kb.errors import ProviderError


def split_options(options: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The request-body fields, and the URL parameters, of an options object (``_`` keys stay local)."""
    params = options.get("_params", {})
    if not isinstance(params, dict):
        raise ProviderError(
            f"{ENV_PREFIX}EMBED_OPTIONS: _params must be a JSON object of URL query parameters"
        )
    return {k: v for k, v in options.items() if not k.startswith("_")}, params


def with_params(path: str, params: dict[str, Any]) -> str:
    return f"{path}?{urlencode(params)}" if params else path


def auth_headers(api_key: str | None, options: dict[str, Any]) -> dict[str, str]:
    """The credential header for a request. Sent with each request, not set on the client, so an injected client
    carries it too."""
    if not api_key:
        return {}
    name = options.get("_auth_header", "Authorization")
    if not isinstance(name, str) or not name:
        raise ProviderError(f"{ENV_PREFIX}EMBED_OPTIONS: _auth_header must be a header name")
    # a bare key under the standard header would be refused by every server, so that name always gets Bearer
    return {name: f"Bearer {api_key}" if name.lower() == "authorization" else api_key}
