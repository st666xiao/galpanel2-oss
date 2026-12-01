"""Credential and sensitive-data scrubbing for MCP responses and errors."""
from __future__ import annotations

import os
import re
from typing import Iterable
from urllib.parse import urlsplit

from galpanel2.core import sites

_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{4,}", re.I)
_AUTH_JSON_RE = re.compile(r'("Authorization"\s*:\s*")[^"]+(")', re.I)
_URL_CREDS_RE = re.compile(r"(https?://)([^:/@\s]+:[^@/\s]+)(@)", re.I)


def collect_secrets() -> tuple[str, ...]:
    """Collect active local secrets (Bangumi token, proxy URL credentials) for redaction."""
    secrets: list[str] = []
    try:
        tok = sites.read_token()
        if tok and len(tok) >= 4:
            secrets.append(tok)
    except Exception:
        pass

    proxy_urls: list[str] = []
    try:
        _mode, p_url = sites.read_proxy_config()
        if p_url:
            proxy_urls.append(p_url)
    except Exception:
        pass
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        val = os.environ.get(var)
        if val:
            proxy_urls.append(val)

    for url in proxy_urls:
        try:
            parts = urlsplit(url)
            if parts.password and len(parts.password) >= 4:
                secrets.append(parts.password)
            if parts.username and parts.password:
                secrets.append(f"{parts.username}:{parts.password}")
        except Exception:
            pass

    # Replace longer secrets first so partial prefixes don't leave tails behind.
    unique = sorted({s for s in secrets if s}, key=len, reverse=True)
    return tuple(unique)


def scrub_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Redact known tokens, Bearer headers, and embedded URL passwords."""
    out = str(text)
    all_secrets = list(collect_secrets()) + [str(s) for s in extra_secrets if s and len(str(s)) >= 4]
    for sec in sorted(set(all_secrets), key=len, reverse=True):
        if sec in out:
            out = out.replace(sec, "[REDACTED]")
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _AUTH_JSON_RE.sub(r"\1[REDACTED]\2", out)
    out = _URL_CREDS_RE.sub(r"\1[REDACTED]\3", out)
    return out


def sanitize_value(value, extra_secrets: Iterable[str] = ()):
    """Recursively scrub strings inside nested dicts/lists/tuples."""
    extras = tuple(extra_secrets)
    if isinstance(value, str):
        return scrub_text(value, extras)
    if isinstance(value, list):
        return [sanitize_value(v, extras) for v in value]
    if isinstance(value, tuple):
        return [sanitize_value(v, extras) for v in value]
    if isinstance(value, dict):
        return {sanitize_value(k, extras): sanitize_value(v, extras) for k, v in value.items()}
    return value
