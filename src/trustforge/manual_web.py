"""Bounded HTTP transport for manual rules scoring; never starts legacy workers."""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from ._version import VERSION

MAX_BODY_BYTES = 128 * 1024
MAX_CONNECTIONS = 16
SUBMIT_PATH = "/api/manual/runs"
RESULT_PATH = "/api/manual/runs/result"
RUN_ID_HEADER = "X-TrustForge-Run-Id"
ALLOWED_METHODS = {
    "/health": "GET",
    "/api/capabilities": "GET",
    RESULT_PATH: "GET",
    SUBMIT_PATH: "POST",
}
ORIGIN_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
CAPABILITIES = {
    "mode": "manual_rules", "manual_scoring": True,
    "llm": False, "background_work": False,
    "automatic_ingestion": False, "legacy_analysis": False,
    "source_verification": "human_provided_unverified",
}


class ManualServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, repository, scorer, *, public_origin=""):
        self.repository = repository
        self.scorer = scorer
        self.public_origin = public_origin
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(address, ManualHandler)

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(10)
        return request, address

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            # Reject at the connection limit without reading a method or body.
            try:
                request.sendall(
                    b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\n"
                    b"Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nConnection: close\r\n\r\n"
                )
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class ManualHandler(BaseHTTPRequestHandler):
    server_version = "TrustForgeManual"
    sys_version = ""

    def log_message(self, format, *args):
        # Request targets, user input and opaque result IDs do not enter logs.
        return

    def _reply(self, status, body, *, allow=None):
        encoded = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        send_body = self.command != "HEAD"
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if send_body:
            self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        if allow is not None:
            self.send_header("Allow", allow)
        self.end_headers()
        self.close_connection = True
        if send_body:
            self.wfile.write(encoded)

    def _error(self, status, code):
        self._reply(status, {"error": code})

    def send_error(self, code, message=None, explain=None):
        # Protocol errors raised by the HTTP handler also use the JSON envelope.
        self._error(code, "method_not_implemented" if code == 501 else "invalid_request")

    def do_GET(self):
        if self.path == "/api/capabilities":
            return self._reply(200, {**CAPABILITIES, "version": VERSION})
        if self.path == "/health":
            try:
                self.server.repository.check_ready()
            except Exception:
                return self._reply(503, {"status": "not_ready", "database": "unavailable", "mode": "manual_rules", "version": VERSION})
            return self._reply(200, {"status": "ok", "database": "postgresql", "mode": "manual_rules", "version": VERSION})
        if self.path != RESULT_PATH:
            return self._error(404, "route_not_enabled")
        ids = self.headers.get_all(RUN_ID_HEADER, [])
        if len(ids) != 1 or len(ids[0]) != 36:
            return self._error(400, "invalid_run_id")
        raw_id = ids[0]
        try:
            if str(uuid.UUID(raw_id)) != raw_id:
                raise ValueError()
        except ValueError:
            return self._error(400, "invalid_run_id")
        try:
            record = self.server.repository.get_run(raw_id)
        except Exception:
            return self._error(503, "persistence_unavailable")
        if record is None:
            return self._error(404, "run_not_found")
        return self._reply(200, record)

    def do_POST(self):
        if self.path != SUBMIT_PATH:
            return self._error(404, "route_not_enabled")
        origins = self.headers.get_all("Origin", [])
        origin = self.headers.get("Origin")
        # Frontend proxy must preserve Origin and configure its exact public origin.
        # Do not infer trust from client-controlled Forwarded or X-Forwarded headers.
        if len(origins) > 1 or self.headers.get("Sec-Fetch-Site") == "cross-site" or (
            origin is not None and (not self.server.public_origin or origin != self.server.public_origin)
        ):
            return self._error(403, "origin_not_allowed")
        if self.headers.get("Transfer-Encoding") is not None:
            return self._error(400, "unsupported_body_encoding")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or len(lengths[0]) > 6 or not lengths[0].isascii() or not lengths[0].isdigit():
            return self._error(411, "content_length_required")
        length = int(lengths[0])
        if not 0 < length <= MAX_BODY_BYTES:
            return self._error(413, "body_size_exceeded")
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            return self._error(415, "json_required")
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                return self._error(400, "incomplete_body")
            payload = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError("nonfinite JSON")))
            record = self.server.scorer(payload)
        except (ValueError, UnicodeError, RecursionError):
            return self._error(400, "invalid_input")
        except (socket.timeout, TimeoutError):
            return self._error(408, "request_timeout")
        try:
            saved = self.server.repository.save_run(record)
            if saved.get("persisted") is not True:
                raise ValueError("missing persistence receipt")
        except Exception as exc:
            from .manual_postgres import StorageLimitError
            if isinstance(exc, StorageLimitError):
                return self._error(429, "manual_storage_limit")
            return self._error(503, "persistence_unavailable")
        return self._reply(201, saved)

    def _method_not_allowed(self):
        return self._reply(405, {"error": "method_not_allowed"}, allow=ALLOWED_METHODS.get(self.path, ""))

    do_HEAD = _method_not_allowed
    do_OPTIONS = _method_not_allowed


def make_server(address, repository=None, scorer=None, *, public_origin=""):
    if repository is None:
        from .manual_postgres import PostgresRunRepository
        repository = PostgresRunRepository.from_env()
    if scorer is None:
        from .manual_service import score_run
        scorer = score_run
    repository.check_ready()
    return ManualServer(address, repository, scorer, public_origin=public_origin)


def main():
    origin = os.getenv("TRUSTFORGE_PUBLIC_ORIGIN", "").strip()
    try:
        parsed = urlsplit(origin)
        host = parsed.hostname or ""
        port = parsed.port
        canonical = f"https://{host}" if port in (None, 443) else f"https://{host}:{port}"
        valid = bool(ORIGIN_HOST.fullmatch(host)) and port != 0 and origin == canonical
    except ValueError:
        valid = False
    if not valid:
        raise SystemExit("TRUSTFORGE_PUBLIC_ORIGIN must be an exact HTTPS origin")
    try:
        server = make_server(("0.0.0.0", int(os.getenv("PORT", "8080"))), public_origin=origin)
    except Exception:
        logging.error("Manual runtime not ready; verify PostgreSQL configuration and approved migration")
        raise SystemExit(1) from None
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
