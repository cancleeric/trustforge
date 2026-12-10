"""Investigation Mode I6: minimal CLI orchestration and report export (#1463).

IO and validation boundary for ``trustforge investigate``.  It validates claim,
URL, request, fixture, timestamp, and export arguments; loads an optional offline
I2 bundle via :func:`trustforge.investigation_fixtures.load_fixture_bundle`; runs
I3 :func:`trustforge.investigation_recovery.recover_request` followed by I5
:func:`trustforge.investigation_report.build_report_from_recovery` synchronously;
and writes ``document.to_markdown()`` / ``document.to_canonical_bytes()`` verbatim.

No live network connectors are registered in this stage.  When ``--fixtures`` is
omitted (or no fixture matches the target URLs), recovery honestly produces an
``unresolved`` report with structured ladder failures rather than fabricating
sources or accessing the network.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, TextIO

from trustforge.investigation_contract import (
    Claim,
    InvestigationContractError,
    InvestigationRequest,
    canonical_json_bytes,
)
from trustforge.investigation_fixtures import (
    FixtureBundle,
    InvestigationFixtureError,
    load_fixture_bundle,
    validate_source_url,
)
from trustforge.investigation_recovery import recover_request
from trustforge.investigation_report import (
    InvestigationReportDocument,
    build_report_from_recovery,
)
from trustforge.investigation_url import canonicalize_url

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
MAX_TEXT_BYTES = 4096

_ISO_UTC = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z", re.ASCII
)
_HEX_PAIR = re.compile(r"[0-9A-Fa-f]{2}\Z", re.ASCII)
_WHITESPACE = re.compile(r"\s+")

# Query/fragment keys that commonly carry credentials, session tokens, or signed
# capabilities.  URLs containing them are rejected at the CLI boundary so secrets
# are never persisted into exported reports or echoed in diagnostics.
_SECRET_PARAM_NAMES = frozenset(
    {
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "token",
        "api_key",
        "apikey",
        "api-key",
        "x-api-key",
        "key",
        "authorization",
        "proxy-authorization",
        "bearer",
        "jwt",
        "client_secret",
        "client-secret",
        "secret",
        "secret_key",
        "private_key",
        "privatekey",
        "password",
        "passwd",
        "pwd",
        "session",
        "sessionid",
        "session_id",
        "awsaccesskeyid",
        "aws_secret_access_key",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        "signature",
        "sig",
    }
)
_SECRET_PARAM_SUFFIXES = (
    "_token",
    "_secret",
    "_password",
    "_apikey",
    "_api_key",
    "apikey",
    "accesskey",
    "privatekey",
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
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+"), r"\1 [REDACTED]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|"
            r"auth[_-]?token|authorization|proxy-authorization|client[_-]?secret|"
            r"private[_-]?key|secret[_-]?key|aws[_-]?secret[_-]?access[_-]?key|"
            r"x-amz-signature|x-amz-security-token|password|passwd|token|secret|"
            r"signature)\b(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"(https?://)[^/@\s]+@"), r"\1[REDACTED]@"),
    (
        re.compile(
            r"\b(?:ghp|gho|ghs|ghr)_[A-Za-z0-9]{16,}\b|"
            r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        "[REDACTED]",
    ),
)


class InvestigationInputError(ValueError):
    """A CLI input or argument combination is invalid (maps to exit code 2)."""


def redact_diagnostic(value: object, *, max_bytes: int = 1000) -> str:
    """Return single-line, secret-redacted, bounded text for CLI diagnostics.

    Never used on exported I5 artifacts, which are written byte-for-byte from
    ``document.to_markdown()`` and ``document.to_canonical_bytes()``.
    """
    text = str(value)
    for pattern, replacement in _REDACT_PATTERNS:
        text = pattern.sub(replacement, text)
    text = "".join(
        ch if (ord(ch) >= 0x20 and not 0x7F <= ord(ch) < 0xA0) else " " for ch in text
    )
    text = _WHITESPACE.sub(" ", text).strip()
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    return encoded[: max_bytes - 3].decode("utf-8", errors="ignore") + "..."


def _decode_param_name(raw: str) -> str:
    """Form/percent-decode a query key without importing any network module."""
    if "%" not in raw and "+" not in raw:
        return raw.lower()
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
    return out.decode("utf-8", errors="replace").lower()


def _secret_param_names(url: str) -> tuple[str, ...]:
    without_fragment, _, fragment = url.partition("#")
    query = without_fragment.partition("?")[2]
    found: set[str] = set()
    for segment in (query, fragment):
        if not segment:
            continue
        for part in re.split(r"[&;]", segment):
            if not part:
                continue
            name = _decode_param_name(part.partition("=")[0])
            if name in _SECRET_PARAM_NAMES or name.endswith(_SECRET_PARAM_SUFFIXES):
                found.add(name)
    return tuple(sorted(found))


def validate_url(url: Any, *, field_name: str = "--url", position: int | None = None) -> str:
    """Validate an absolute HTTP(S) target URL and reject embedded credentials."""
    label = f"{field_name} #{position}" if position is not None else field_name
    if not isinstance(url, str) or not url.strip():
        raise InvestigationInputError(f"{label} must be a non-empty absolute http(s) URL")
    candidate = url.strip()
    try:
        candidate.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvestigationInputError(f"{label} contains unpaired Unicode surrogates") from exc
    scheme_sep = candidate.find("://")
    if scheme_sep != -1:
        authority = re.split(r"[/?#]", candidate[scheme_sep + 3 :], maxsplit=1)[0]
        if "@" in authority:
            raise InvestigationInputError(f"{label} must not contain embedded credentials")
    secret_names = _secret_param_names(candidate)
    if secret_names:
        raise InvestigationInputError(
            f"{label} must not contain credential/secret parameters: {', '.join(secret_names)}"
        )
    try:
        validate_source_url(candidate, field_name=label)
        canonicalize_url(candidate)
    except InvestigationContractError as exc:
        raise InvestigationInputError(
            f"{label} is not a valid absolute http(s) URL: {redact_diagnostic(exc)}"
        ) from exc
    return candidate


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
            f"--as-of is not a valid UTC calendar timestamp: {value!r}"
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
    if len(encoded) > MAX_TEXT_BYTES:
        raise InvestigationInputError(f"{name} exceeds {MAX_TEXT_BYTES} bytes")
    return text


def _digest_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]
    return f"{prefix}-{digest}"


@dataclass(frozen=True, slots=True)
class InvestigationSpec:
    """Validated inputs for one synchronous offline-first investigation run."""

    claims: tuple[str, ...] = ()
    target_urls: tuple[str, ...] = ()
    subject: str = ""
    request: InvestigationRequest | None = None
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
        for name in ("fixtures_path", "out_dir", "output_path"):
            raw_path = getattr(self, name)
            if raw_path is not None:
                if not isinstance(raw_path, (str, Path)) or not str(raw_path).strip():
                    raise InvestigationInputError(f"{name} must be a non-empty path")
                object.__setattr__(self, name, Path(raw_path))
        if not isinstance(self.subject, str):
            raise InvestigationInputError("--subject must be a string")
        if self.request is not None and not isinstance(self.request, InvestigationRequest):
            raise InvestigationInputError("request must be an InvestigationRequest or None")
        if self.request is not None and self.subject:
            raise InvestigationInputError(
                "--subject cannot be combined with --request; set subject in the request JSON"
            )

        claims = tuple(
            _check_text(f"--claim #{index}", text)
            for index, text in enumerate(self.claims, 1)
        )
        if len(claims) > MAX_CLI_CLAIMS:
            raise InvestigationInputError(
                f"too many --claim values ({len(claims)} > {MAX_CLI_CLAIMS})"
            )
        if len(set(claims)) != len(claims):
            raise InvestigationInputError("duplicate --claim text is not allowed")
        object.__setattr__(self, "claims", claims)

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
        object.__setattr__(self, "target_urls", urls)

        if self.subject:
            object.__setattr__(self, "subject", _check_text("--subject", self.subject))

        if not claims and not urls:
            raise InvestigationInputError(
                "provide at least one investigation target via --claim or --url"
            )

        if self.as_of is not None:
            object.__setattr__(self, "as_of", validate_as_of(self.as_of))

        if self.output_path is not None:
            if self.export_format == "both":
                raise InvestigationInputError(
                    "--output requires --format markdown or --format json; use --out for both"
                )
            allowed = (".json",) if self.export_format == "json" else (".md", ".markdown")
            if self.output_path.suffix.lower() not in allowed:
                raise InvestigationInputError(
                    f"--output must end with {' or '.join(allowed)} "
                    f"when --format {self.export_format}"
                )
            if self.output_path.is_symlink() or (
                self.output_path.exists() and not self.output_path.is_file()
            ):
                raise InvestigationInputError(
                    f"--output is not a regular file path: {self.output_path}"
                )
        if self.out_dir.exists() and not self.out_dir.is_dir():
            raise InvestigationInputError(f"--out is not a directory: {self.out_dir}")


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
    """Load and validate an I1 ``InvestigationRequest`` JSON file."""
    if not path.exists():
        raise InvestigationInputError(f"request file not found: {path}")
    if path.is_symlink() or not path.is_file():
        raise InvestigationInputError(f"request path is not a regular file: {path}")
    try:
        if path.stat().st_size > MAX_REQUEST_BYTES:
            raise InvestigationInputError(
                f"request file exceeds {MAX_REQUEST_BYTES} bytes: {path}"
            )
        raw = path.read_bytes()
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite,
        )
    except InvestigationInputError:
        raise
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise InvestigationInputError(
            f"cannot read --request JSON: {redact_diagnostic(exc)}"
        ) from exc
    if not isinstance(data, dict):
        raise InvestigationInputError("--request JSON must be an object")
    if "request_id" not in data and isinstance(data.get("request"), dict):
        data = data["request"]
    try:
        return InvestigationRequest.from_dict(data)
    except (InvestigationContractError, KeyError, TypeError, ValueError) as exc:
        raise InvestigationInputError(
            f"invalid --request contract: {redact_diagnostic(exc)}"
        ) from exc


def load_bundle(path: Path | None) -> FixtureBundle | None:
    """Load a verified offline I2 fixture bundle; never touches the network."""
    if path is None:
        return None
    if not path.exists():
        raise InvestigationInputError(f"fixture bundle not found: {path}")
    if not path.is_file():
        raise InvestigationInputError(f"fixture bundle is not a regular file: {path}")
    bundle = load_fixture_bundle(path)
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


def build_request_and_claims(
    spec: InvestigationSpec, *, as_of: str
) -> tuple[InvestigationRequest, tuple[Claim, ...], dict[str, tuple[str, ...]]]:
    """Pure: derive the I1 request, unlinked claims, and per-claim target URLs."""
    urls = spec.target_urls
    if spec.request is not None:
        request = spec.request
        investigation_id = _digest_id("inv", request.request_id)
    else:
        subject = spec.subject or (
            spec.claims[0] if spec.claims else f"URL source check: {urls[0]}"
        )
        subject = _check_text("subject", subject)
        seed = hashlib.sha256(
            canonical_json_bytes(
                {
                    "subject": subject,
                    "claims": list(spec.claims),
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
    for text in spec.claims:
        cid = _digest_id("claim", text)
        claims.append(Claim(claim_id=cid, investigation_id=investigation_id, text=text))
        if urls:
            targets_by_claim[cid] = urls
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


def build_report(
    spec: InvestigationSpec, *, bundle: FixtureBundle | None = None
) -> InvestigationReportDocument:
    """Pure: synchronously run I3 recovery and assemble the I5 report document."""
    as_of = spec.as_of or utc_now_iso()
    request, claims, targets_by_claim = build_request_and_claims(spec, as_of=as_of)
    batch = recover_request(
        request,
        claims,
        bundle=bundle,
        target_urls_by_claim=targets_by_claim,
        generated_at=as_of,
    )
    return build_report_from_recovery(
        batch,
        report_id=_report_id(request, claims, targets_by_claim, as_of),
        as_of=as_of,
        fixtures=bundle.fixtures if bundle is not None else (),
    )


def export_report(
    document: InvestigationReportDocument,
    *,
    export_format: str = "both",
    out_dir: Path = Path(DEFAULT_OUT_DIR),
    output_path: Path | None = None,
) -> tuple[Path, ...]:
    """Write I5 Markdown and/or canonical JSON verbatim; return written paths."""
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
        targets.append((output_path, payload))
    else:
        if export_format in {"markdown", "both"}:
            targets.append((out_dir / MARKDOWN_FILENAME, document.to_markdown().encode("utf-8")))
        if export_format in {"json", "both"}:
            targets.append((out_dir / JSON_FILENAME, document.to_canonical_bytes()))

    for path, _ in targets:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise OSError(f"refusing to write report to non-regular path: {path}")
    written: list[Path] = []
    for path, payload in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        written.append(path)
    return tuple(written)


def run_investigation(spec: InvestigationSpec) -> InvestigationRunResult:
    """Synchronous CLI pipeline: load bundle -> recover/assemble -> export."""
    if not isinstance(spec, InvestigationSpec):
        raise InvestigationInputError("spec must be an InvestigationSpec")
    bundle = load_bundle(spec.fixtures_path)
    document = build_report(spec, bundle=bundle)
    written = export_report(
        document,
        export_format=spec.export_format,
        out_dir=spec.out_dir,
        output_path=spec.output_path,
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


def spec_from_args(args: argparse.Namespace) -> InvestigationSpec:
    """Convert parsed ``investigate`` argparse flags into a validated spec."""
    request = (
        parse_request_file(Path(_optional_path(args.request, "--request")))
        if args.request is not None
        else None
    )
    fixtures_path = _optional_path(args.fixtures, "--fixtures")
    out_dir = _optional_path(args.out, "--out") or Path(DEFAULT_OUT_DIR)
    output_path = _optional_path(args.output, "--output")
    if args.subject is not None and not args.subject.strip():
        raise InvestigationInputError("--subject must be a non-empty, non-whitespace string")
    return InvestigationSpec(
        claims=tuple(args.claim or ()),
        target_urls=tuple(args.url or ()),
        subject=args.subject or "",
        request=request,
        fixtures_path=fixtures_path,
        as_of=args.as_of,
        export_format=args.format,
        out_dir=out_dir,
        output_path=output_path,
        fail_on_unresolved=bool(args.fail_on_unresolved),
    )


def _print_summary(result: InvestigationRunResult, out: TextIO) -> None:
    doc = result.document
    print(f"Investigation report {doc.report_id} (as_of {doc.as_of})", file=out)
    for claim in doc.claims:
        level = claim.evidence_level or "none"
        groups = claim.group_summary
        print(
            f"  {claim.claim_id}: {claim.status} [{level}] "
            f"independent_groups={groups['independent_group_count']} "
            f"contradicting_groups={groups['contradicting_group_count']} "
            f"snapshots={groups['article_count']}",
            file=out,
        )
    for path in result.written_files:
        print(f"wrote {path}", file=out)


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
