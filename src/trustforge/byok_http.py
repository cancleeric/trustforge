"""Bounded HTTP adapter; never logs request contents or provider exceptions."""
import json
import ipaddress
import os
import queue
import ssl
import threading
import time

from . import byok

POST_PATHS = {"/api/byok/models", "/api/byok/test", "/api/byok/narrative"}
KEY_HEADER = "X-TrustForge-Provider-Key"


def single(headers, name):
    values = headers.get_all(name, [])
    if len(values) != 1:
        raise byok.ByokError()
    return values[0]


def secure_transport(handler, origin):
    try:
        loopback = ipaddress.ip_address(handler.client_address[0]).is_loopback
    except (ValueError, AttributeError):
        loopback = False
    if origin.startswith("http://"):
        return loopback
    if isinstance(handler.connection, ssl.SSLSocket):
        return True
    return (os.environ.get("TRUSTFORGE_TRUST_PROXY") == "1"
            and os.environ.get("TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS") == "1"
            and handler.headers.get_all("X-Forwarded-Proto", []) == ["https"])


def handle(handler):
    key = None
    try:
        if "?" in handler.path or "#" in handler.path:
            raise byok.ByokError()
        if handler.command == "GET" and handler.path == "/api/byok/providers":
            if handler.headers.get_all(KEY_HEADER, []):
                raise byok.ByokError()
            return 200, json.dumps({"ok": True, "data": byok.metadata()})
        if handler.command != "POST" or handler.path not in POST_PATHS:
            raise byok.ByokError()
        enabled, origins = byok.policy()
        if not enabled:
            raise byok.ByokError("byok_disabled", 503)
        origin = single(handler.headers, "Origin")
        if origin not in origins or not secure_transport(handler, origin):
            raise byok.ByokError()
        if (single(handler.headers, "Content-Type").lower() != "application/json"
                or handler.headers.get("Transfer-Encoding")):
            raise byok.ByokError()
        size = single(handler.headers, "Content-Length")
        if not size.isascii() or not size.isdigit() or len(size) > 6 or not 1 <= int(size) <= byok.MAX_BODY:
            raise byok.ByokError()
        key_values = handler.headers.get_all(KEY_HEADER, [])
        if len(key_values) > 1:
            raise byok.ByokError()
        key = key_values[0] if key_values else None
        if key is not None and (
            not 1 <= len(key) <= 4096
            or any(not 33 <= ord(c) <= 126 for c in key)
        ):
            raise byok.ByokError()
        deadline = time.monotonic() + byok.TOTAL_SECONDS
        # Close the input socket at the deadline too: Content-Length must not enable slow reads.
        def stop_input():
            try:
                handler.connection.shutdown(2)
            except OSError:
                pass
        timer = threading.Timer(byok.TOTAL_SECONDS, stop_input)
        timer.daemon = True
        timer.start()
        try:
            raw = handler.rfile.read(int(size))
        finally:
            timer.cancel()
        if len(raw) != int(size):
            raise byok.ByokError()
        payload = byok.strict_json(raw)
        action = handler.path.rsplit("/", 1)[-1]
        provider = byok.validate(action, payload)
        if key is None:
            key = byok.installer_key_for(provider)
            if key is None:
                raise byok.ByokError()
        if not byok.SLOTS.acquire(blocking=False):
            raise byok.ByokError("server_busy", 429)
        result = queue.Queue(maxsize=1)
        def run(request_key=key):
            try:
                result.put((200, {"ok": True, "data": byok.execute(action, payload, request_key, deadline=deadline)}))
            except byok.ByokError as error:
                result.put((error.status, {"ok": False, "error": {"code": error.code, "message": error.code}}))
            except Exception:
                result.put((502, {"ok": False, "error": {"code": "provider_unavailable", "message": "provider_unavailable"}}))
            finally:
                byok.SLOTS.release()
        threading.Thread(target=run, daemon=True).start()
        try:
            status, body = result.get(timeout=max(.001, deadline-time.monotonic()))
        except queue.Empty:
            raise byok.ByokError("provider_timeout_unknown", 502) from None
        return status, json.dumps(body)
    except byok.ByokError as error:
        handler.close_connection = True
        return error.status, json.dumps({"ok": False, "error": {"code": error.code, "message": error.code}})
    except Exception:
        handler.close_connection = True
        return 400, json.dumps({"ok": False, "error": {"code": "invalid_request", "message": "invalid_request"}})
    finally:
        key = None
        if handler.headers.get_all(KEY_HEADER, []):
            del handler.headers[KEY_HEADER]
