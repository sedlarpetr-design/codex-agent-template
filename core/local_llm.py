"""Loopback-only generation for configured local model routes."""

import http.client
import json
import re
from urllib.parse import urlsplit


def _ollama(endpoint, path, payload=None):
    connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port or 11435, timeout=90)
    try:
        body = json.dumps(payload).encode() if payload is not None else None
        connection.request("POST" if body else "GET", path, body=body,
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            return {}
        raw = response.read(1_000_001)
        return json.loads(raw) if len(raw) <= 1_000_000 else {}
    finally:
        connection.close()


def local_generator(route):
    """Return a generator for this installed route, or None when unavailable."""
    model = route.get("model")
    max_tokens = route.get("max_tokens")
    if route.get("provider") != "local" or type(max_tokens) is not int or max_tokens <= 0 or not isinstance(model, str):
        return None
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+(?::[a-zA-Z0-9_.-]+)?", model) or "cloud" in model.casefold():
        return None
    try:
        endpoint = urlsplit(route.get("endpoint", "http://127.0.0.1:11435"))
        if (endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "::1"}
                or endpoint.username or endpoint.password or endpoint.path not in ("", "/")
                or endpoint.query or endpoint.fragment):
            return None
        installed = _ollama(endpoint, "/api/tags").get("models", ())
        installed_model = next((item for item in installed if item.get("name") == model
                                and item.get("size", 0) > 0
                                and not item.get("remote_host") and not item.get("remote_model")), None)
        if installed_model is None:
            return None
    except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
        return None

    def generate(prompt):
        if len(prompt) > 6000:
            return None
        try:
            response = _ollama(endpoint, "/api/generate", {
                "model": model, "prompt": prompt, "stream": False, "think": False,
                "options": {"temperature": 0, "num_predict": max_tokens},
            }).get("response")
        except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
            return None
        return response.strip() if isinstance(response, str) and response.strip() else None

    digest = installed_model.get("digest")
    if isinstance(digest, str) and re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", digest):
        generate.review_identity = {"model": model, "digest": digest, "max_tokens": max_tokens,
                                    "generator_version": 1}
    return generate
