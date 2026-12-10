"""Investigation Mode I4 canonical URL normalization (#1461, review round 2).

Self-contained, deterministic RFC 3986 HTTP(S) URL canonicalizer with explicit
tracking-parameter stripping.  Imports no ``urllib`` or network modules.

Rules (:func:`canonicalize_url`)
--------------------------------
1. Only absolute ``http``/``https`` URLs are groupable.  Credentials,
   backslashes, whitespace/control characters, malformed hosts/ports, invalid
   percent-escapes, and lone surrogates are rejected
   (:func:`try_canonicalize_url` returns ``None`` instead of raising).
2. Scheme and host are lowercased; a single trailing DNS root dot is removed;
   IPv6 literals are formatted with :attr:`ipaddress.IPv6Address.compressed`.
   ``www.`` is *not* stripped and path case is preserved.
3. Default ports (``http:80``, ``https:443``) are removed; non-default ports are
   kept.  ``http`` and ``https`` remain distinct schemes.
4. Fragments (``#...``) are always stripped; an empty path becomes ``/``.
5. Path and query components decode ASCII *unreserved* percent-escapes
   (``%7E`` -> ``~``) and uppercase the hex of remaining escapes (``%2f`` ->
   ``%2F``); reserved escapes such as ``%2F`` are never decoded.  Literal
   dot-segments in the path are resolved per RFC 3986 section 5.2.4
   (``/a/../b`` -> ``/b``) after unreserved decoding, preserving duplicate
   slashes.
6. Tracking query keys are stripped case-insensitively (after form/percent
   decoding the key): prefixes ``utm_``, ``piwik_``, ``matomo_`` and exact keys
   in :data:`TRACKING_QUERY_PARAMS`.  Generic keys such as ``ref``, ``source``,
   ``mc_*``/``pk_*`` outside the explicit list are preserved because they can
   carry document semantics.
7. Remaining query parameters are stably sorted by ``(normalized_name,
   original_index)`` so distinct keys get a canonical order while decoded-equal
   repeated keys (``?tag=b&%74ag=a``) keep their original relative order.
   Bare keys (``?flag``) stay distinct from ``?flag=``; empty ``&`` segments
   and an empty trailing ``?`` are omitted.
"""

from __future__ import annotations

import ipaddress
import re
from types import MappingProxyType
from typing import Any, Mapping

from trustforge.investigation_contract import InvestigationContractError

TRACKING_QUERY_PREFIXES: tuple[str, ...] = (
    "utm_",
    "piwik_",
    "matomo_",
)

TRACKING_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "twclid",
        "ttclid",
        "igshid",
        "li_fat_id",
        "spm",
        "ref_src",
        "ref_url",
        "mc_cid",
        "mc_eid",
        "pk_campaign",
        "pk_kwd",
        "pk_source",
        "pk_medium",
        "pk_content",
    }
)

DEFAULT_PORTS: Mapping[str, int] = MappingProxyType({"http": 80, "https": 443})

_MAX_URL_BYTES = 2048
_URL = re.compile(
    r"(?P<scheme>https?)://"
    r"(?P<host>\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.?)"
    r"(?::(?P<port>[0-9]{1,5}))?"
    r"(?P<path>/[^?#]*)?"
    r"(?:\?(?P<query>[^#]*))?"
    r"(?:#(?P<fragment>.*))?\Z",
    re.IGNORECASE,
)
_HEX_PAIR = re.compile(r"[0-9A-Fa-f]{2}\Z", re.ASCII)
_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)


class InvestigationRelationError(InvestigationContractError):
    """A source relation or canonical URL input violates the I4 boundary."""


def _check_url_utf8(url: str) -> None:
    try:
        encoded = url.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvestigationRelationError("url contains unpaired Unicode surrogates") from exc
    if len(encoded) > _MAX_URL_BYTES:
        raise InvestigationRelationError(f"url exceeds {_MAX_URL_BYTES} bytes")


def _percent_decode_form_name(raw_name: str) -> str:
    """Decode form/percent-encoded query keys without urllib; fail safe to raw."""
    if "%" not in raw_name and "+" not in raw_name:
        return raw_name
    text = raw_name.replace("+", " ")
    out = bytearray()
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "%" and i + 2 < len(text) and _HEX_PAIR.match(text[i + 1 : i + 3]):
            out.append(int(text[i + 1 : i + 3], 16))
            i += 3
        else:
            out.extend(ch.encode("utf-8"))
            i += 1
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return raw_name


def is_tracking_param(raw_name: str) -> bool:
    """True when a raw query parameter name is a known tracking/click-id key."""
    lowered = _percent_decode_form_name(raw_name).lower()
    if lowered in TRACKING_QUERY_PARAMS:
        return True
    return any(lowered.startswith(prefix) for prefix in TRACKING_QUERY_PREFIXES)


def _normalize_pct(component: str) -> str:
    """Decode RFC 3986 unreserved escapes and uppercase remaining hex escapes."""
    if "%" not in component:
        return component
    out: list[str] = []
    i = 0
    while i < len(component):
        ch = component[i]
        if ch == "%":
            if i + 2 >= len(component) or not _HEX_PAIR.match(component[i + 1 : i + 3]):
                raise InvestigationRelationError(
                    f"component has an invalid percent-escape: {component!r}"
                )
            byte = int(component[i + 1 : i + 3], 16)
            decoded = chr(byte)
            out.append(decoded if decoded in _UNRESERVED else f"%{byte:02X}")
            i += 3
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 section 5.2.4 remove_dot_segments for an absolute HTTP path."""
    if not path:
        return "/"
    remaining = path
    out: list[str] = []
    while remaining:
        if remaining.startswith("../"):
            remaining = remaining[3:]
        elif remaining.startswith("./"):
            remaining = remaining[2:]
        elif remaining.startswith("/./"):
            remaining = "/" + remaining[3:]
        elif remaining == "/.":
            remaining = "/"
        elif remaining.startswith("/../"):
            remaining = "/" + remaining[4:]
            if out:
                out.pop()
        elif remaining == "/..":
            remaining = "/"
            if out:
                out.pop()
        elif remaining in {".", ".."}:
            remaining = ""
        else:
            start = 1 if remaining.startswith("/") else 0
            slash = remaining.find("/", start)
            if slash == -1:
                out.append(remaining)
                remaining = ""
            else:
                out.append(remaining[:slash])
                remaining = remaining[slash:]
    return "".join(out) or "/"


def _canonicalize_query(query: str) -> str:
    kept: list[tuple[str, int, str]] = []
    for index, part in enumerate(query.split("&")):
        if not part:
            continue
        raw_name, sep, raw_value = part.partition("=")
        if is_tracking_param(raw_name):
            continue
        norm_name = _normalize_pct(raw_name)
        norm_value = _normalize_pct(raw_value)
        kept.append((norm_name, index, f"{norm_name}{sep}{norm_value}"))
    kept.sort(key=lambda item: (item[0], item[1]))
    return "&".join(item[2] for item in kept)


def canonicalize_url(url: str) -> str:
    """Return the deterministic canonical grouping key for an HTTP(S) URL."""
    if not isinstance(url, str) or not url:
        raise InvestigationRelationError(f"url must be a 1-{_MAX_URL_BYTES} byte URL")
    _check_url_utf8(url)
    if "\\" in url or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise InvestigationRelationError(
            f"url contains whitespace, control characters, or backslashes: {url!r}"
        )
    match = _URL.match(url)
    if match is None:
        raise InvestigationRelationError(f"url must be an absolute http(s) URL: {url!r}")

    scheme = match.group("scheme").lower()
    raw_host = match.group("host")
    if raw_host.startswith("["):
        try:
            host = "[" + ipaddress.IPv6Address(raw_host[1:-1]).compressed + "]"
        except ValueError as exc:
            raise InvestigationRelationError(f"url has an invalid IPv6 host: {url!r}") from exc
    else:
        host = raw_host.lower()
        if host.endswith("."):
            host = host[:-1]
        labels = host.split(".")
        if not host or len(host) > 253 or any(
            not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
            for label in labels
        ):
            raise InvestigationRelationError(f"url has an invalid host: {url!r}")

    port_text = match.group("port")
    port_suffix = ""
    if port_text is not None:
        port = int(port_text)
        if not (1 <= port <= 65535):
            raise InvestigationRelationError(f"url has an invalid port: {url!r}")
        if port != DEFAULT_PORTS[scheme]:
            port_suffix = f":{port}"

    path = _remove_dot_segments(_normalize_pct(match.group("path") or "/"))
    query = match.group("query")
    query_suffix = ""
    if query is not None:
        canonical_query = _canonicalize_query(query)
        if canonical_query:
            query_suffix = "?" + canonical_query

    return f"{scheme}://{host}{port_suffix}{path}{query_suffix}"


def try_canonicalize_url(url: Any) -> str | None:
    """Return the canonical URL key, or ``None`` when ``url`` is not groupable."""
    if not isinstance(url, str) or not url:
        return None
    try:
        return canonicalize_url(url)
    except InvestigationRelationError:
        return None


__all__ = [
    "DEFAULT_PORTS",
    "TRACKING_QUERY_PARAMS",
    "TRACKING_QUERY_PREFIXES",
    "InvestigationRelationError",
    "canonicalize_url",
    "is_tracking_param",
    "try_canonicalize_url",
]
