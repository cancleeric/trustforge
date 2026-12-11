"""Investigation Mode I6: minimal CLI orchestration and report export (#1463).

IO and validation boundary for ``trustforge investigate``.  It validates claim,
URL, request, fixture, timestamp, and export arguments; loads an optional offline
I2 bundle via :func:`trustforge.investigation_fixtures.load_fixture_bundle`; runs
I3 :func:`trustforge.investigation_recovery.recover_request` followed by I5
:func:`trustforge.investigation_report.build_report_from_recovery` synchronously;
and atomically writes ``document.to_markdown()`` / ``document.to_canonical_bytes()``
verbatim via :mod:`trustforge.safe_fs`.

Claim–URL binding and evidence isolation
----------------------------------------
``--url`` binds to the nearest preceding ``--claim``::

    investigate --claim "A" --url https://a.example/1 \\
                --claim "B" --url https://b.example/1 --url https://b.example/2

URLs are never broadcast across claims.  A claim with no bound ``--url`` runs
against an **empty** source scope and honestly reports ``unresolved`` — it never
falls back to scanning the whole fixture bundle.  With no ``--claim`` at all,
``--url`` values form a single URL-scoped claim.  Programmatic callers (I7) can
pass ``cases=(ClaimTarget(text=..., target_urls=(...)), ...)`` explicitly.

No live network connectors are registered in this stage.  When ``--fixtures`` is
omitted (or no fixture matches a claim's target URLs), recovery honestly produces
an ``unresolved`` report with structured ladder failures rather than fabricating
sources or accessing the network.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence, TextIO

from trustforge.investigation_contract import (
    Claim,
    InvestigationContractError,
    InvestigationRequest,
    SourceRelation,
    SourceSnapshot,
    canonical_json_bytes,
)
from trustforge.investigation_fixtures import (
    FixtureBundle,
    InvestigationFixtureError,
    SourceFixture,
    load_fixture_bundle,
    validate_source_url,
)
from trustforge.investigation_recovery import RecoveryBatchResult, recover_request
from trustforge.investigation_recovery_models import fixture_url_components
from trustforge.investigation_report import (
    InvestigationReportDocument,
    build_report_from_recovery,
)
from trustforge.investigation_url import canonicalize_url
from trustforge.safe_fs import read_regular_file, write_atomic

EXIT_OK = 0
EXIT_EXECUTION_ERROR = 1
EXIT_INPUT_ERROR = 2
EXIT_UNRESOLVED = 3

DEFAULT_OUT_DIR = "out"
MARKDOWN_FILENAME = "investigation_report.md"
JSON_FILENAME = "investigation_report.json"
EXPORT_FORMATS: tuple[str, ...] = ("markdown", "json", "both")
MAX_CLI_CLAIMS = 100
MAX_CLI_URLS = 100
MAX_REQUEST_BYTES = 1_048_576
MAX_BUNDLE_BYTES = 4_194_304
MAX_TEXT_BYTES = 4096
MAX_DECODE_ROUNDS = 4
MAX_PARAM_SCAN_BUDGET = 512

_ISO_UTC = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z", re.ASCII
)
_HEX_PAIR = re.compile(r"[0-9A-Fa-f]{2}\Z", re.ASCII)
_WHITESPACE = re.compile(r"\s+")
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):(.*)$", re.DOTALL)
_AUTHORITY_SPLIT_RE = re.compile(r"[/?#]")
_PARAM_SPLIT_RE = re.compile(r"[&;?]")
_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*:(?://+|/+|\\+)?)[^/@\s]+@")

# Query/fragment keys that commonly carry credentials, session tokens, or signed
# capabilities.  Both exact lowercase names and separator-stripped compact forms
# (``api_key`` / ``api-key`` / ``myapi_key`` -> ``apikey``) are checked.
_SECRET_PARAM_NAMES = frozenset(
    {
        "key",
        "token",
        "jwt",
        "bearer",
        "basic",
        "assertion",
        "secret",
        "password",
        "passwd",
        "pwd",
        "passphrase",
        "passcode",
        "session",
        "signature",
        "sig",
        "credential",
        "credentials",
        "authorization",
        "proxy-authorization",
        "api_key",
        "api-key",
        "apikey",
        "x-api-key",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "authtoken",
        "client_secret",
        "client-secret",
        "secret_key",
        "secretkey",
        "private_key",
        "privatekey",
        "session_id",
        "sessionid",
        "session_key",
        "sessionkey",
        "auth_key",
        "authkey",
        "awsaccesskeyid",
        "aws_secret_access_key",
        "aws_credential",
        "aws_credentials",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        "signing_key",
        "encryption_key",
    }
)
_SECRET_COMPACT_NAMES = frozenset(
    {
        "apikey",
        "xapikey",
        "accesskey",
        "secretaccesskey",
        "awsaccesskeyid",
        "awssecretaccesskey",
        "awscredential",
        "awscredentials",
        "xamzsignature",
        "xamzcredential",
        "xamzsecuritytoken",
        "proxyauthorization",
    }
)
_SECRET_COMPACT_SUFFIXES = (
    "token",
    "apikey",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "privatekey",
    "secretkey",
    "sessionkey",
    "authkey",
    "accesskey",
    "credential",
    "credentials",
    "signingkey",
    "encryptionkey",
)

_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*"
            r"PRIVATE KEY-----.*?"
            r"-----END [A-Z0-9 ]*"
            r"PRIVATE KEY-----",
            re.DOTALL,
        ),
        "[REDACTED PRIVATE KEY]",
    ),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+"), r"\1 [REDACTED]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|"
            r"auth[_-]?token|authtoken|authorization|proxy-authorization|client[_-]?secret|"
            r"private[_-]?key|privatekey|secret[_-]?key|secretkey|session[_-]?key|sessionkey|"
            r"aws[_-]?secret[_-]?access[_-]?key|aws[_-]?credential|credential|credentials|"
            r"x-amz-signature|x-amz-security-token|password|passwd|passphrase|token|secret|"
            r"signature)\b(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
        ),
        r"\1\2[REDACTED]",
    ),
    (_USERINFO_RE, r"\1[REDACTED]@"),
    (
        re.compile(
            r"\b(?:ghp|gho|ghs|ghr)_[A-Za-z0-9]{8,}\b|"
            r"\bgithub_pat_[A-Za-z0-9_]{8,}\b"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{6,}\b"), "[REDACTED]"),
    (re.compile(r"\b[sr]k[_-](?:live|test)_[A-Za-z0-9]{6,}\b"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        "[REDACTED]",
    ),
)


class InvestigationInputError(ValueError):
    """A CLI input or argument combination is invalid (maps to exit code 2)."""


def _single_line(text: str) -> str:
    """Strip C0/DEL/C1 control characters and flatten whitespace to one line."""
    cleaned = "".join(
        ch if (ord(ch) >= 0x20 and not 0x7F <= ord(ch) < 0xA0) else " " for ch in text
    )
    return _WHITESPACE.sub(" ", cleaned).strip()


def redact_diagnostic(value: object, *, max_bytes: int = 1000) -> str:
    """Return single-line, secret-redacted, bounded text for CLI diagnostics.

    Never used on exported I5 artifacts, which are written byte-for-byte from
    ``document.to_markdown()`` and ``document.to_canonical_bytes()``.
    """
    text = _single_line(str(value))
    for pattern, replacement in _REDACT_PATTERNS:
        text = pattern.sub(replacement, text)
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    if max_bytes <= 3:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    return encoded[: max_bytes - 3].decode("utf-8", errors="ignore") + "..."


def _percent_decode_once(raw: str) -> str:
    """Form/percent-decode once without importing any network module."""
    if "%" not in raw and "+" not in raw:
        return raw
    text = raw.replace("+", " ")
    out = bytearray()
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "%" and i + 2 < len(text) and _HEX_PAIR.match(text[i + 1 : i + 3]):
            out.append(int(text[i + 1 : i + 3], 16))
            i += 3
        else:
            out.extend(ch.encode("utf-8", errors="replace"))
            i += 1
    return out.decode("utf-8", errors="replace")


def _decode_iterative(raw: str) -> tuple[str, bool]:
    """Decode up to ``MAX_DECODE_ROUNDS``; ``False`` means still encoded (fail closed)."""
    current = raw
    for _ in range(MAX_DECODE_ROUNDS):
        if "%" not in current and "+" not in current:
            return current, True
        nxt = _percent_decode_once(current)
        if nxt == current:
            return current, True
        current = nxt
    return current, _percent_decode_once(current) == current


def _normalize_param_text(raw: str) -> str:
    """Strip zero-width/format (Cf) characters and apply NFKC compatibility folding."""
    stripped = "".join(ch for ch in raw if unicodedata.category(ch) != "Cf")
    return unicodedata.normalize("NFKC", stripped)


def _is_secret_param_name(decoded_name: str) -> bool:
    lowered = _normalize_param_text(decoded_name).lower()
    if lowered in _SECRET_PARAM_NAMES:
        return True
    compact = re.sub(r"[\s_\-]+", "", lowered)
    return compact in _SECRET_COMPACT_NAMES or compact.endswith(_SECRET_COMPACT_SUFFIXES)


def _scan_param_segment(
    segment: str, *, depth: int, found: set[str], budget: list[int]
) -> bool:
    """Scan query/fragment (including router queries and nested URLs) for secrets."""
    if not segment:
        return True
    if depth > 2:
        return False
    for part in _PARAM_SPLIT_RE.split(segment):
        if not part:
            continue
        budget[0] -= 1
        if budget[0] < 0:
            return False
        raw_key, sep, raw_val = part.partition("=")
        key, ok = _decode_iterative(raw_key)
        if not ok:
            return False
        key = _normalize_param_text(key)
        if _is_secret_param_name(key):
            found.add(key.lower())
        # Fail closed on delimiter injection inside a decoded key (including a
        # fully percent-encoded query string such as ?token%3Dabc).
        if any(ch in key for ch in ("=", "&", ";", "?", "#")):
            if not _scan_param_segment(key, depth=depth + 1, found=found, budget=budget):
                return False
            continue
        if raw_val and any(ch in raw_val for ch in ("%", "?", "&", ";", "#", "=")):
            val, ok = _decode_iterative(raw_val)
            if not ok:
                return False
            val = _normalize_param_text(val)
            if any(ch in val for ch in ("?", "&", ";", "#", "=")):
                if not _scan_param_segment(val, depth=depth + 1, found=found, budget=budget):
                    return False
    return True


def _secret_param_names(url: str) -> tuple[str, ...]:
    without_fragment, _, fragment = url.partition("#")
    query = without_fragment.partition("?")[2]
    found: set[str] = set()
    budget = [MAX_PARAM_SCAN_BUDGET]
    for segment in (query, fragment):
        if not _scan_param_segment(segment, depth=0, found=found, budget=budget):
            raise InvestigationInputError(
                "URL has an unverifiable or excessively nested query/fragment encoding"
            )
    return tuple(sorted(found))


def _split_authority(value: str) -> tuple[str, str]:
    authority = _AUTHORITY_SPLIT_RE.split(value, maxsplit=1)[0]
    return authority, value[len(authority) :]


def _normalize_url(url: str) -> str:
    """Strip fragment and lowercase scheme/host (path and query stay verbatim)."""
    without_fragment = url.partition("#")[0]
    match = _SCHEME_RE.match(without_fragment)
    if match is None:
        return without_fragment
    scheme = match.group(1).lower()
    rest = without_fragment[len(match.group(1)) + 1 :]
    if rest.startswith("//"):
        authority, tail = _split_authority(rest[2:])
        return f"{scheme}://{authority.lower()}{tail}"
    return f"{scheme}:{rest}"


def validate_url(url: Any, *, field_name: str = "--url", position: int | None = None) -> str:
    """Validate an absolute HTTP(S) target URL and return a fragment-free URL.

    Structural checks run before any contract parser so malformed URLs containing
    credentials (``https:/u:p@h``, ``https:///u:p@h``, backslashes, uppercase
    schemes) are rejected with classified messages that never echo the raw URL.
    """
    label = f"{field_name} #{position}" if position is not None else field_name
    if not isinstance(url, str) or not url.strip():
        raise InvestigationInputError(f"{label} must be a non-empty absolute http(s) URL")
    candidate = url.strip()
    try:
        candidate.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvestigationInputError(f"{label} contains unpaired Unicode surrogates") from exc
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in candidate):
        raise InvestigationInputError(f"{label} must not contain whitespace or control characters")
    if "\\" in candidate:
        raise InvestigationInputError(f"{label} must not contain backslashes")
    scheme_match = _SCHEME_RE.match(candidate)
    if scheme_match is None or scheme_match.group(1).lower() not in {"http", "https"}:
        raise InvestigationInputError(f"{label} must be an absolute http(s) URL")
    rest = scheme_match.group(2)
    if not rest.startswith("//"):
        raise InvestigationInputError(f"{label} must be an absolute http(s) URL with // authority")
    authority, _ = _split_authority(rest[2:])
    if not authority:
        raise InvestigationInputError(f"{label} must include a host")
    if "@" in authority:
        raise InvestigationInputError(f"{label} must not contain embedded credentials")

    secret_names = _secret_param_names(candidate)
    if secret_names:
        raise InvestigationInputError(
            f"{label} must not contain credential/secret parameters: {', '.join(secret_names)}"
        )

    # Fragments are client-side routers/anchors, not source identity; strip them
    # after secret inspection and normalize scheme/host case for fixture matching.
    normalized = _normalize_url(candidate)
    try:
        validate_source_url(normalized, field_name=label)
        canonicalize_url(normalized)
    except InvestigationContractError as exc:
        raise InvestigationInputError(
            f"{label} is not a valid absolute http(s) URL (check host, port, and percent-escapes)"
        ) from exc
    return normalized


def validate_as_of(value: Any) -> str:
    """Validate a strict ISO-8601 UTC timestamp (``YYYY-MM-DDTHH:MM:SSZ``)."""
    if not isinstance(value, str) or not _ISO_UTC.match(value):
        raise InvestigationInputError(
            "--as-of must be an ISO-8601 UTC timestamp (YYYY-MM-DDTHH:MM:SSZ), "
            f"got {redact_diagnostic(value)!r}"
        )
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise InvestigationInputError(
            f"--as-of is not a valid UTC calendar timestamp: {redact_diagnostic(value)!r}"
        ) from exc
    return value


def utc_now_iso() -> str:
    """Return the current UTC time truncated to whole seconds for I1/I5."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_text(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvestigationInputError(f"{name} must be a non-empty, non-whitespace string")
    text = value.strip()
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvestigationInputError(f"{name} contains unpaired Unicode surrogates") from exc
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) < 0xA0 for ch in text):
        raise InvestigationInputError(f"{name} must not contain control characters")
    if len(encoded) > MAX_TEXT_BYTES:
        raise InvestigationInputError(f"{name} exceeds {MAX_TEXT_BYTES} bytes")
    return text


def _digest_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]
    return f"{prefix}-{digest}"


def _coerce_path(raw: Any, name: str) -> Path | None:
    if raw is None:
        return None
    if not isinstance(raw, (str, Path)) or not str(raw).strip():
        raise InvestigationInputError(f"{name} must be a non-empty path")
    return Path(raw)


def _resolve_parent(path: Path) -> Path:
    """Resolve parent-directory aliases (e.g. macOS /var, /tmp), keeping leaf name."""
    return path.parent.resolve() / path.name


def _same_file_path(left: Path, right: Path) -> bool:
    try:
        if left.exists() and right.exists() and os.path.samefile(left, right):
            return True
    except OSError:
        pass
    return _resolve_parent(left) == _resolve_parent(right)


@dataclass(frozen=True, slots=True)
class ClaimTarget:
    """One claim text paired with its explicit target URL scope."""

    text: str
    target_urls: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.target_urls, (str, bytes)):
            raise InvestigationInputError("ClaimTarget.target_urls must be a sequence of strings")
        object.__setattr__(self, "text", _check_text("claim", self.text))
        urls = tuple(
            dict.fromkeys(
                validate_url(url, field_name="claim target URL", position=index)
                for index, url in enumerate(self.target_urls, 1)
            )
        )
        object.__setattr__(self, "target_urls", urls)


@dataclass(frozen=True, slots=True)
class InvestigationSpec:
    """Validated inputs for one synchronous offline-first investigation run.

    ``cases`` carries explicit per-claim URL bindings and is mutually exclusive
    with ``claims`` / ``target_urls``.  The ``claims`` + ``target_urls`` shortcut
    accepts at most one claim when URLs are supplied (never broadcasting URLs
    across multiple claims); claims without URLs run against an empty scope.
    """

    claims: tuple[str, ...] = ()
    target_urls: tuple[str, ...] = ()
    cases: tuple[ClaimTarget, ...] = ()
    subject: str = ""
    request: InvestigationRequest | None = None
    request_path: Path | None = None
    fixtures_path: Path | None = None
    as_of: str | None = None
    export_format: str = "both"
    out_dir: Path = Path(DEFAULT_OUT_DIR)
    output_path: Path | None = None
    fail_on_unresolved: bool = False

    def __post_init__(self) -> None:
        if self.export_format not in EXPORT_FORMATS:
            raise InvestigationInputError(f"--format must be one of {EXPORT_FORMATS}")
        if isinstance(self.claims, (str, bytes)) or isinstance(self.target_urls, (str, bytes)):
            raise InvestigationInputError("--claim and --url must be sequences of strings")
        if isinstance(self.cases, (str, bytes)) or any(
            not isinstance(case, ClaimTarget) for case in self.cases
        ):
            raise InvestigationInputError("cases must be a sequence of ClaimTarget")
        request_path = _coerce_path(self.request_path, "request_path")
        fixtures_path = _coerce_path(self.fixtures_path, "fixtures_path")
        out_dir = _coerce_path(self.out_dir, "out_dir")
        output_path = _coerce_path(self.output_path, "output_path")
        assert out_dir is not None
        object.__setattr__(self, "request_path", request_path)
        object.__setattr__(self, "fixtures_path", fixtures_path)
        object.__setattr__(self, "out_dir", out_dir)
        object.__setattr__(self, "output_path", output_path)

        if not isinstance(self.subject, str):
            raise InvestigationInputError("--subject must be a string")
        if self.request is not None and not isinstance(self.request, InvestigationRequest):
            raise InvestigationInputError("request must be an InvestigationRequest or None")
        if self.request is not None and self.subject:
            raise InvestigationInputError(
                "--subject cannot be combined with --request; set subject in the request JSON"
            )

        if self.cases and (self.claims or self.target_urls):
            raise InvestigationInputError("pass either cases or claims/target_urls, not both")

        if self.cases:
            if len(self.cases) > MAX_CLI_CLAIMS:
                raise InvestigationInputError(f"too many cases ({len(self.cases)} > {MAX_CLI_CLAIMS})")
            if sum(len(c.target_urls) for c in self.cases) > MAX_CLI_URLS:
                raise InvestigationInputError(f"too many target URLs (max {MAX_CLI_URLS})")
            texts = [c.text for c in self.cases]
            if len(set(texts)) != len(texts):
                raise InvestigationInputError(
                    "duplicate --claim text is not allowed; merge its --url values under one --claim"
                )
            object.__setattr__(self, "claims", tuple(texts))
            object.__setattr__(self, "target_urls", ())
        else:
            claims = tuple(
                _check_text(f"--claim #{index}", text)
                for index, text in enumerate(self.claims, 1)
            )
            if len(claims) > MAX_CLI_CLAIMS:
                raise InvestigationInputError(
                    f"too many --claim values ({len(claims)} > {MAX_CLI_CLAIMS})"
                )
            if len(set(claims)) != len(claims):
                raise InvestigationInputError(
                    "duplicate --claim text is not allowed; merge its --url values under one --claim"
                )
            if len(self.target_urls) > MAX_CLI_URLS:
                raise InvestigationInputError(
                    f"too many --url values ({len(self.target_urls)} > {MAX_CLI_URLS})"
                )
            urls = tuple(
                dict.fromkeys(
                    validate_url(url, position=index)
                    for index, url in enumerate(self.target_urls, 1)
                )
            )
            if len(claims) > 1 and urls:
                raise InvestigationInputError(
                    "multiple claims require explicit per-claim URL bindings "
                    "(--claim TEXT --url URL ... per claim, or cases=...)"
                )
            object.__setattr__(self, "claims", claims)
            object.__setattr__(self, "target_urls", urls)
            if len(claims) == 1:
                object.__setattr__(self, "cases", (ClaimTarget(text=claims[0], target_urls=urls),))
            elif len(claims) > 1:
                object.__setattr__(self, "cases", tuple(ClaimTarget(text=c) for c in claims))

        if self.subject:
            object.__setattr__(self, "subject", _check_text("--subject", self.subject))

        if not self.cases and not self.target_urls:
            raise InvestigationInputError(
                "provide at least one investigation target via --claim or --url"
            )

        if self.as_of is not None:
            object.__setattr__(self, "as_of", validate_as_of(self.as_of))

        if output_path is not None:
            if self.export_format == "both":
                raise InvestigationInputError(
                    "--output requires --format markdown or --format json; use --out for both"
                )
            allowed = (".json",) if self.export_format == "json" else (".md", ".markdown")
            if output_path.suffix.lower() not in allowed:
                raise InvestigationInputError(
                    f"--output must end with {' or '.join(allowed)} "
                    f"when --format {self.export_format}"
                )
            targets = (output_path,)
        else:
            if out_dir.exists() and not out_dir.is_dir():
                raise InvestigationInputError(f"--out is not a directory: {out_dir}")
            targets = tuple(
                out_dir / name
                for fmt, name in (("markdown", MARKDOWN_FILENAME), ("json", JSON_FILENAME))
                if self.export_format in {fmt, "both"}
            )
        for input_path in (request_path, fixtures_path):
            if input_path is not None and any(_same_file_path(t, input_path) for t in targets):
                raise InvestigationInputError(
                    f"output path must not overwrite input file: {input_path}"
                )


@dataclass(frozen=True, slots=True)
class InvestigationRunResult:
    """Exported I5 document, written artifact paths, and process exit code."""

    document: InvestigationReportDocument
    written_files: tuple[Path, ...]
    exit_code: int


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InvestigationInputError(f"duplicate JSON key in --request: {key!r}")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> Any:
    raise InvestigationInputError(f"non-finite JSON number in --request: {value}")


def parse_request_file(path: Path) -> InvestigationRequest:
    """Load and validate an I1 ``InvestigationRequest`` JSON file via pinned fd."""
    if path.is_symlink():
        raise InvestigationInputError(f"request path must not be a symlink: {path}")
    try:
        raw, _ = read_regular_file(_resolve_parent(path), maximum_bytes=MAX_REQUEST_BYTES)
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite,
        )
    except InvestigationInputError:
        raise
    except FileNotFoundError as exc:
        raise InvestigationInputError(f"request file not found: {path}") from exc
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise InvestigationInputError(
            f"cannot read --request JSON: {redact_diagnostic(exc)}"
        ) from exc
    if not isinstance(data, dict):
        raise InvestigationInputError("--request JSON must be an object")
    if "request" in data:
        if set(data) != {"request"} or not isinstance(data["request"], dict):
            raise InvestigationInputError(
                '--request envelope must be exactly {"request": {...}} with no extra keys'
            )
        data = data["request"]
    try:
        request = InvestigationRequest.from_dict(data)
        _check_text("request.subject", request.subject)
        _check_text("request.question", request.question)
        return request
    except (InvestigationContractError, KeyError, TypeError, ValueError) as exc:
        raise InvestigationInputError(
            f"invalid --request contract: {redact_diagnostic(exc)}"
        ) from exc


def _precheck_manifest_urls(raw: bytes) -> None:
    """Reject credential-bearing fixture URLs before SourceFixture echoes ``url!r``."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return  # malformed manifests are reported by load_fixture_bundle below
    if not isinstance(data, dict) or not isinstance(data.get("fixtures"), list):
        return
    for index, item in enumerate(data["fixtures"]):
        if not isinstance(item, dict):
            continue
        fid = item.get("fixture_id") if isinstance(item.get("fixture_id"), str) else f"#{index + 1}"
        for field_name in ("requested_url", "canonical_url"):
            url = item.get(field_name)
            if not isinstance(url, str) or not url:
                continue
            if _USERINFO_RE.search(url):
                raise InvestigationFixtureError(
                    f"fixture {fid} {field_name} must not contain embedded credentials"
                )
            try:
                secret_names = _secret_param_names(url)
            except InvestigationInputError as exc:
                raise InvestigationFixtureError(f"fixture {fid} {field_name}: {exc}") from exc
            if secret_names:
                raise InvestigationFixtureError(
                    f"fixture {fid} {field_name} must not contain credential/secret parameters: "
                    + ", ".join(secret_names)
                )


def load_bundle(path: Path | None) -> FixtureBundle | None:
    """Load a verified offline I2 fixture bundle; never touches the network."""
    if path is None:
        return None
    if path.is_symlink():
        raise InvestigationInputError(f"fixture bundle must not be a symlink: {path}")
    if not path.exists():
        raise InvestigationInputError(f"fixture bundle not found: {path}")
    if not path.is_file():
        raise InvestigationInputError(f"fixture bundle is not a regular file: {path}")
    resolved = _resolve_parent(path)
    try:
        raw, _ = read_regular_file(resolved, maximum_bytes=MAX_BUNDLE_BYTES)
    except FileNotFoundError as exc:
        raise InvestigationInputError(f"fixture bundle not found: {path}") from exc
    except OSError as exc:
        raise InvestigationInputError(f"cannot read fixture bundle: {redact_diagnostic(exc)}") from exc
    _precheck_manifest_urls(raw)
    try:
        bundle = load_fixture_bundle(resolved)
    except InvestigationFixtureError as exc:
        raise InvestigationFixtureError(redact_diagnostic(exc)) from exc
    for fixture in bundle.fixtures:
        for field_name, url in (
            ("requested_url", fixture.requested_url),
            ("canonical_url", fixture.canonical_url),
        ):
            if not url:
                continue
            try:
                validate_url(url, field_name=field_name)
            except InvestigationInputError as exc:
                raise InvestigationFixtureError(
                    f"fixture {fixture.fixture_id} rejected: {exc}"
                ) from exc
    return bundle


def _normalized_url_components(
    fixtures: Sequence[SourceFixture],
) -> dict[str, frozenset[str]]:
    """Connected components over normalized ``requested_url`` / ``canonical_url``."""
    parent: dict[str, str] = {}

    def _find(node: str) -> str:
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def _union(left: str, right: str) -> None:
        ra, rb = _find(left), _find(right)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    for fx in fixtures:
        req = _normalize_url(fx.requested_url)
        _find(req)
        if fx.canonical_url:
            _union(req, _normalize_url(fx.canonical_url))
    members: dict[str, set[str]] = {}
    for url in parent:
        members.setdefault(_find(url), set()).add(url)
    frozen = {root: frozenset(urls) for root, urls in members.items()}
    return {
        fx.fixture_id: frozen[_find(_normalize_url(fx.requested_url))] for fx in fixtures
    }


def _scoped_sub_bundle(
    bundle: FixtureBundle, target_urls: tuple[str, ...], *, scope_id: str
) -> FixtureBundle:
    """Return a bundle restricted to ``target_urls`` components (empty if unbound).

    URL components union normalized ``requested_url`` and ``canonical_url``, so
    every mirror/archive retains its ``live_original`` / ``unresolved_source``
    anchor inside the same component regardless of host case or fragments.
    """
    if not target_urls:
        fixtures: tuple[SourceFixture, ...] = ()
        relations: tuple[SourceRelation, ...] = ()
    else:
        components = _normalized_url_components(bundle.fixtures)
        targets = {_normalize_url(u) for u in target_urls}
        fixtures = tuple(f for f in bundle.fixtures if components[f.fixture_id] & targets)
        sids = {f.snapshot.snapshot_id for f in fixtures if f.snapshot is not None}
        relations = tuple(
            r for r in bundle.relations if r.from_snapshot in sids and r.to_snapshot in sids
        )
    return FixtureBundle(
        bundle_id=_digest_id("bundle-scope", scope_id),
        description=f"URL-scoped view of {bundle.bundle_id}",
        created_at=bundle.created_at,
        fixtures=fixtures,
        relations=relations,
    )


def _same_origin_closure(
    fixtures: Sequence[SourceFixture],
    cited_sids: set[str],
    effective_relations: Sequence[SourceRelation],
) -> tuple[tuple[SourceSnapshot, ...], tuple[SourceRelation, ...]]:
    """Keep cited snapshots plus their full same-origin components and star edges."""
    if not cited_sids:
        return (), ()
    components = _normalized_url_components(fixtures)
    parent: dict[str, str] = {}

    def _find(node: str) -> str:
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def _union(left: str, right: str) -> None:
        ra, rb = _find(left), _find(right)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    snap_by_id: dict[str, SourceSnapshot] = {}
    by_source: dict[str, str] = {}
    by_hash: dict[str, str] = {}
    by_url: dict[str, str] = {}
    for fx in fixtures:
        snap = fx.snapshot
        if snap is None:
            continue
        sid = snap.snapshot_id
        snap_by_id[sid] = snap
        _union(sid, by_source.setdefault(snap.source_id, sid))
        _union(sid, by_hash.setdefault(snap.content_hash, sid))
        for key in components[fx.fixture_id]:
            _union(sid, by_url.setdefault(key, sid))
    for rel in effective_relations:
        if rel.relation in {"same_source_group", "derives_from"} or rel.independence == "same_entity":
            _union(rel.from_snapshot, rel.to_snapshot)

    kept_roots = {_find(sid) for sid in cited_sids if sid in snap_by_id}
    kept = {sid for sid in snap_by_id if _find(sid) in kept_roots}
    snapshots = tuple(sorted((snap_by_id[sid] for sid in kept), key=lambda s: s.snapshot_id))
    relations = tuple(
        r for r in effective_relations if r.from_snapshot in kept and r.to_snapshot in kept
    )
    return snapshots, relations


def build_request_and_claims(
    spec: InvestigationSpec, *, as_of: str
) -> tuple[InvestigationRequest, tuple[Claim, ...], dict[str, tuple[str, ...]]]:
    """Pure: derive the I1 request, unlinked claims, and per-claim target URLs."""
    cases = spec.cases
    urls = spec.target_urls  # non-empty only in URL-only mode
    first_text = cases[0].text if cases else f"URL source check: {urls[0]}"
    if spec.request is not None:
        request = spec.request
        investigation_id = _digest_id("inv", request.request_id)
    else:
        subject = _check_text("subject", spec.subject or first_text)
        seed = hashlib.sha256(
            canonical_json_bytes(
                {
                    "subject": subject,
                    "cases": [
                        {"text": c.text, "target_urls": list(c.target_urls)} for c in cases
                    ],
                    "target_urls": list(urls),
                }
            )
        ).hexdigest()
        request = InvestigationRequest(
            request_id=_digest_id("req-cli", seed),
            subject=subject,
            question="What is the verified source and evidence status of the submitted claims?",
            created_at=as_of,
            scope_tags=("cli",),
        )
        investigation_id = _digest_id("inv-cli", seed)

    claims: list[Claim] = []
    targets_by_claim: dict[str, tuple[str, ...]] = {}
    for case in cases:
        cid = _digest_id("claim", case.text)
        claims.append(Claim(claim_id=cid, investigation_id=investigation_id, text=case.text))
        if case.target_urls:
            targets_by_claim[cid] = case.target_urls
    if not claims:
        if spec.subject or spec.request is not None:
            text = spec.subject or request.subject
        elif len(urls) == 1:
            text = f"Verify captured sources for {urls[0]}"
        else:
            text = (
                f"Verify captured sources for {urls[0]} and "
                f"{len(urls) - 1} additional target URL(s)"
            )
        cid = _digest_id("claim-url", *urls)
        claims.append(Claim(claim_id=cid, investigation_id=investigation_id, text=text))
        targets_by_claim[cid] = urls
    return request, tuple(claims), targets_by_claim


def _report_id(
    request: InvestigationRequest,
    claims: tuple[Claim, ...],
    targets_by_claim: Mapping[str, tuple[str, ...]],
    as_of: str,
) -> str:
    seed = hashlib.sha256(
        canonical_json_bytes(
            {
                "request": request.to_dict(),
                "claims": [c.to_dict() for c in claims],
                "target_urls_by_claim": {
                    key: list(value) for key, value in sorted(targets_by_claim.items())
                },
                "as_of": as_of,
            }
        )
    ).hexdigest()
    return _digest_id("rep", request.request_id, seed)


def _verbatim_covers_scope(sub_bundle: FixtureBundle, claim_urls: tuple[str, ...]) -> bool:
    if not sub_bundle.fixtures:
        return True
    verbatim = fixture_url_components(sub_bundle.fixtures)
    targets = set(claim_urls)
    return all(verbatim[fx.fixture_id] & targets for fx in sub_bundle.fixtures)


def build_report(
    spec: InvestigationSpec, *, bundle: FixtureBundle | None = None
) -> InvestigationReportDocument:
    """Pure: run per-claim scoped I3 recovery and assemble a narrowed I5 report.

    Callers must pass ``bundle=load_bundle(spec.fixtures_path)`` explicitly to
    investigate offline fixtures; ``bundle=None`` means no offline sources and
    yields an honest ``unresolved`` report for every claim.
    """
    if not isinstance(spec, InvestigationSpec):
        raise InvestigationInputError("spec must be an InvestigationSpec")
    as_of = spec.as_of or utc_now_iso()
    active_bundle = bundle if bundle is not None else FixtureBundle(
        bundle_id="bundle-none",
        description="No offline fixture bundle supplied",
        created_at=as_of,
        fixtures=(),
        relations=(),
    )
    request, claims, targets_by_claim = build_request_and_claims(spec, as_of=as_of)

    results = []
    enrichment_fixtures: dict[str, SourceFixture] = {}
    scoped_relations: dict[str, SourceRelation] = {}
    for claim in claims:
        claim_urls = targets_by_claim.get(claim.claim_id, ())
        sub_bundle = _scoped_sub_bundle(active_bundle, claim_urls, scope_id=claim.claim_id)
        for fx in sub_bundle.fixtures:
            enrichment_fixtures[fx.fixture_id] = fx
        for rel in sub_bundle.effective_relations():
            scoped_relations[rel.relation_id] = rel
        # sub_bundle is already scoped symmetrically.  Only re-apply I3's verbatim
        # URL filter when it selects the exact same fixtures (i.e. no fixture
        # required host-case/fragment normalization to match).
        pass_targets = bool(claim_urls) and _verbatim_covers_scope(sub_bundle, claim_urls)
        single = recover_request(
            request,
            (claim,),
            bundle=sub_bundle,
            target_urls_by_claim={claim.claim_id: claim_urls} if pass_targets else {},
            generated_at=as_of,
        )
        results.append(single.results[0])

    cited_sids = {snap.snapshot_id for result in results for snap in result.snapshots}
    closure_snaps, closure_rels = _same_origin_closure(
        tuple(enrichment_fixtures.values()), cited_sids, tuple(scoped_relations.values())
    )
    batch = RecoveryBatchResult(
        request=request,
        results=tuple(results),
        snapshots=closure_snaps,
        relations=closure_rels,
    )
    return build_report_from_recovery(
        batch,
        report_id=_report_id(request, claims, targets_by_claim, as_of),
        as_of=as_of,
        fixtures=tuple(enrichment_fixtures.values()),
    )


def _atomic_write(path: Path, payload: bytes) -> None:
    """Write via ``safe_fs.write_atomic`` after resolving parent-directory aliases."""
    write_atomic(_resolve_parent(path), payload, immutable=False)


def export_report(
    document: InvestigationReportDocument,
    *,
    export_format: str = "both",
    out_dir: Path = Path(DEFAULT_OUT_DIR),
    output_path: Path | None = None,
    protected_paths: Sequence[Path] = (),
) -> tuple[Path, ...]:
    """Atomically write I5 Markdown and/or canonical JSON verbatim.

    All targets are pre-flighted (symlink / non-regular / input self-overwrite)
    before any file is written so a bad second target cannot leave a mixed pair.
    """
    if not isinstance(document, InvestigationReportDocument):
        raise InvestigationInputError("document must be an InvestigationReportDocument")
    if export_format not in EXPORT_FORMATS:
        raise InvestigationInputError(f"--format must be one of {EXPORT_FORMATS}")
    targets: list[tuple[Path, bytes]] = []
    if output_path is not None:
        if export_format == "both":
            raise InvestigationInputError(
                "--output requires --format markdown or --format json; use --out for both"
            )
        payload = (
            document.to_canonical_bytes()
            if export_format == "json"
            else document.to_markdown().encode("utf-8")
        )
        targets.append((Path(output_path), payload))
    else:
        out = Path(out_dir)
        if export_format in {"markdown", "both"}:
            targets.append((out / MARKDOWN_FILENAME, document.to_markdown().encode("utf-8")))
        if export_format in {"json", "both"}:
            targets.append((out / JSON_FILENAME, document.to_canonical_bytes()))

    for path, _ in targets:
        resolved = _resolve_parent(path)
        if path.is_symlink() or (resolved.exists() and not resolved.is_file()):
            raise OSError(f"refusing to write report to non-regular path: {path}")
        for protected in protected_paths:
            if _same_file_path(resolved, protected):
                raise InvestigationInputError(
                    f"output path must not overwrite input file: {protected}"
                )
    for path, payload in targets:
        _atomic_write(path, payload)
    return tuple(path for path, _ in targets)


def run_investigation(spec: InvestigationSpec) -> InvestigationRunResult:
    """Synchronous CLI pipeline: load bundle -> recover/assemble -> atomic export.

    Batch callers (I7) should construct one ``InvestigationSpec`` per case with
    its own distinct ``out_dir`` so concurrent/sequential cases never overwrite
    each other's ``investigation_report.{md,json}`` artifacts.
    """
    if not isinstance(spec, InvestigationSpec):
        raise InvestigationInputError("spec must be an InvestigationSpec")
    bundle = load_bundle(spec.fixtures_path)
    document = build_report(spec, bundle=bundle)
    written = export_report(
        document,
        export_format=spec.export_format,
        out_dir=spec.out_dir,
        output_path=spec.output_path,
        protected_paths=tuple(
            p for p in (spec.request_path, spec.fixtures_path) if p is not None
        ),
    )
    code = (
        EXIT_UNRESOLVED
        if spec.fail_on_unresolved and document.summary.unresolved > 0
        else EXIT_OK
    )
    return InvestigationRunResult(document=document, written_files=written, exit_code=code)


def _optional_path(raw: str | None, flag: str) -> Path | None:
    if raw is None:
        return None
    if not raw.strip():
        raise InvestigationInputError(f"{flag} must be a non-empty path")
    return Path(raw)


def _cases_from_events(
    events: Sequence[tuple[str, str]],
) -> tuple[ClaimTarget, ...] | None:
    """Fold ordered ``--claim`` / ``--url`` events into explicit per-claim bindings.

    Returns ``None`` when no ``--claim`` appeared (URL-only mode).
    """
    cases: list[ClaimTarget] = []
    leading_urls: list[str] = []
    current_text: str | None = None
    current_urls: list[str] = []

    def _flush() -> None:
        nonlocal current_text, current_urls
        if current_text is not None:
            cases.append(ClaimTarget(text=current_text, target_urls=tuple(current_urls)))
        current_text, current_urls = None, []

    for flag, value in events:
        if flag == "--claim":
            _flush()
            current_text = value
        elif flag == "--url":
            if current_text is None:
                leading_urls.append(value)
            else:
                current_urls.append(value)
        else:
            raise InvestigationInputError(f"unsupported claim/url flag: {flag}")
    _flush()
    if cases and leading_urls:
        raise InvestigationInputError(
            "--url before the first --claim cannot be paired; "
            "place each --url after the --claim it belongs to"
        )
    return tuple(cases) if cases else None


def spec_from_args(args: argparse.Namespace) -> InvestigationSpec:
    """Convert parsed ``investigate`` argparse flags into a validated spec."""
    request_path = _optional_path(args.request, "--request")
    request = parse_request_file(request_path) if request_path is not None else None
    fixtures_path = _optional_path(args.fixtures, "--fixtures")
    out_dir = _optional_path(args.out, "--out") or Path(DEFAULT_OUT_DIR)
    output_path = _optional_path(args.output, "--output")
    if args.subject is not None and not args.subject.strip():
        raise InvestigationInputError("--subject must be a non-empty, non-whitespace string")

    events = getattr(args, "claim_url_events", None)
    cases = _cases_from_events(events) if events is not None else None
    return InvestigationSpec(
        cases=cases or (),
        # Without ordered events, pass claims/target_urls straight through so
        # InvestigationSpec rejects ambiguous multi-claim URL broadcasting.
        claims=tuple(args.claim or ()) if events is None else (),
        target_urls=tuple(args.url or ()) if (events is None or cases is None) else (),
        subject=args.subject or "",
        request=request,
        request_path=request_path,
        fixtures_path=fixtures_path,
        as_of=args.as_of,
        export_format=args.format,
        out_dir=out_dir,
        output_path=output_path,
        fail_on_unresolved=bool(args.fail_on_unresolved),
    )


def _print_summary(result: InvestigationRunResult, out: TextIO) -> None:
    doc = result.document
    print(f"Investigation report {_single_line(doc.report_id)} (as_of {_single_line(doc.as_of)})", file=out)
    for claim in doc.claims:
        level = claim.evidence_level or "none"
        groups = claim.group_summary
        print(
            f"  {_single_line(claim.claim_id)}: {_single_line(claim.status)} [{_single_line(level)}] "
            f"independent_groups={groups['independent_group_count']} "
            f"contradicting_groups={groups['contradicting_group_count']} "
            f"snapshots={groups['article_count']}",
            file=out,
        )
    for path in result.written_files:
        print(f"wrote {_single_line(str(path))}", file=out)


def run_cli(
    args: argparse.Namespace, *, stdout: TextIO | None = None, stderr: TextIO | None = None
) -> int:
    """CLI entry: map input errors to 2, execution/contract errors to 1, else 0/3."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    try:
        spec = spec_from_args(args)
        result = run_investigation(spec)
    except InvestigationInputError as exc:
        print(f"error: {redact_diagnostic(exc)}", file=err)
        return EXIT_INPUT_ERROR
    except Exception as exc:  # noqa: BLE001 - CLI boundary emits redacted error, never a traceback
        detail = redact_diagnostic(f"{type(exc).__name__}: {exc}")
        print(f"error: {detail}", file=err)
        return EXIT_EXECUTION_ERROR

    if not getattr(args, "quiet", False):
        _print_summary(result, out)
    if result.exit_code == EXIT_UNRESOLVED:
        print(
            f"error: {result.document.summary.unresolved} unresolved claim(s) "
            "(--fail-on-unresolved)",
            file=err,
        )
    return result.exit_code


__all__ = [
    "DEFAULT_OUT_DIR",
    "EXPORT_FORMATS",
    "EXIT_EXECUTION_ERROR",
    "EXIT_INPUT_ERROR",
    "EXIT_OK",
    "EXIT_UNRESOLVED",
    "JSON_FILENAME",
    "MARKDOWN_FILENAME",
    "MAX_CLI_CLAIMS",
    "MAX_CLI_URLS",
    "ClaimTarget",
    "InvestigationInputError",
    "InvestigationRunResult",
    "InvestigationSpec",
    "build_report",
    "build_request_and_claims",
    "export_report",
    "load_bundle",
    "parse_request_file",
    "redact_diagnostic",
    "run_cli",
    "run_investigation",
    "spec_from_args",
    "utc_now_iso",
    "validate_as_of",
    "validate_url",
]
