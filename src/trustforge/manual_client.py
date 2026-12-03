"""Remote-only client for the manual runtime; no DB or legacy pipeline imports."""
from __future__ import annotations

import argparse
import ipaddress
import json
import sys
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_BODY_BYTES = 128 * 1024
RESULT_PATH = "/api/manual/runs/result"
RUN_ID_HEADER = "X-TrustForge-Run-Id"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_base_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise ValueError("URL must be an origin without credentials, path, query or fragment")
    if not parsed.hostname:
        raise ValueError("URL requires a hostname")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("invalid URL port") from exc
    local = parsed.hostname.lower() == "localhost"
    try:
        local = local or ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        pass
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
        raise ValueError("HTTPS required except for loopback development")
    return value.rstrip("/")


def request_json(base_url: str, path: str, payload: dict | None = None, *, run_id: str | None = None) -> dict:
    base_url = validate_base_url(base_url)
    try:
        data = None if payload is None else json.dumps(
            payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("input contains text that cannot be encoded as UTF-8") from None
    if data is not None and len(data) > MAX_BODY_BYTES:
        raise ValueError("input exceeds 128 KiB")
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if run_id is not None:
        if str(uuid.UUID(run_id)) != run_id:
            raise ValueError("run_id must be a canonical UUID")
        headers[RUN_ID_HEADER] = run_id
    request = Request(base_url + path, data=data, headers=headers)
    try:
        with build_opener(NoRedirect()).open(request, timeout=20) as response:
            body = response.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise ValueError("response exceeds client limit")
            result = json.loads(body)
            if not isinstance(result, dict):
                raise ValueError("unexpected API response")
            return result
    except HTTPError as exc:
        raise ValueError(f"API request failed (HTTP {exc.code})") from None
    except (URLError, TimeoutError, OSError):
        raise ValueError("API connection failed") from None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="TrustForge manual-rules remote client (no LLM)")
    parser.add_argument("--url", required=True, help="HTTPS origin of the manual frontend/API")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("health")
    submit = sub.add_parser("submit")
    submit.add_argument("input", type=Path, help="JSON input file, at most 128 KiB")
    read = sub.add_parser("get")
    read.add_argument("run_id")
    args = parser.parse_args(argv)
    try:
        if args.command == "health":
            result = request_json(args.url, "/health")
        elif args.command == "get":
            result = request_json(args.url, RESULT_PATH, run_id=args.run_id)
        else:
            with args.input.open("rb") as handle:
                raw = handle.read(MAX_BODY_BYTES + 1)
            if len(raw) > MAX_BODY_BYTES:
                raise ValueError("input exceeds 128 KiB")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("input must be a JSON object")
            result = request_json(args.url, "/api/manual/runs", payload)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
        return 0
    except (ValueError, OSError, UnicodeError, RecursionError):
        # Neither local file names, supplied evidence nor remote exception details are logged.
        print("Manual request failed; check input, API readiness and connection.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
