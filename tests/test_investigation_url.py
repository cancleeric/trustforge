"""Investigation Mode I4 canonical URL normalization tests (#1461 round 2).

Covers RFC 3986 equivalence (unreserved percent-decoding, uppercase remaining
escapes, dot-segment resolution, compressed IPv6), tracking-key narrowing,
query semantics preservation, decoded-equal repeated-key order, and the offline
import boundary.
"""

from __future__ import annotations

import pathlib
import socket
import subprocess
import sys
import urllib.request
from typing import Any

import pytest

from trustforge.investigation_url import (
    DEFAULT_PORTS,
    TRACKING_QUERY_PARAMS,
    TRACKING_QUERY_PREFIXES,
    InvestigationRelationError,
    canonicalize_url,
    is_tracking_param,
    try_canonicalize_url,
)

MODULE_PATH = (
    pathlib.Path(__file__).parent.parent / "src" / "trustforge" / "investigation_url.py"
)


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network access is forbidden in investigation URL tests")

    for attr in ("connect", "connect_ex", "sendto", "sendmsg"):
        if hasattr(socket.socket, attr):
            monkeypatch.setattr(socket.socket, attr, _forbidden)
    for attr in ("create_connection", "getaddrinfo", "gethostbyname", "getnameinfo"):
        monkeypatch.setattr(socket, attr, _forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("HTTPS://Example.COM/Story", "https://example.com/Story"),
        ("https://example.com", "https://example.com/"),
        ("https://example.com?a=1", "https://example.com/?a=1"),
        ("https://example.com./a", "https://example.com/a"),
        ("http://example.com:80/a", "http://example.com/a"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("https://example.com:0443/a", "https://example.com/a"),
        ("https://example.com:8443/a", "https://example.com:8443/a"),
        ("http://example.com:8080/a", "http://example.com:8080/a"),
        ("https://[2001:DB8::1]:443/a", "https://[2001:db8::1]/a"),
        ("https://[2001:0db8:0:0:0:0:0:1]:8443/a", "https://[2001:db8::1]:8443/a"),
        ("https://[::FFFF:192.0.2.1]/a", "https://[::ffff:192.0.2.1]/a"),
        ("https://example.com/story#section-2", "https://example.com/story"),
        ("https://example.com/story#:~:text=hello", "https://example.com/story"),
        ("https://example.com/story#", "https://example.com/story"),
        (
            "https://example.com/story?utm_source=rss&utm_medium=feed&id=42",
            "https://example.com/story?id=42",
        ),
        ("https://example.com/story?UTM_SOURCE=rss&%75tm_medium=feed&mc_cid=x&mc_eid=y", "https://example.com/story"),
        ("https://example.com/story?fbclid=abc&gclid=def&msclkid=ghi", "https://example.com/story"),
        ("https://example.com/story?twclid=1&ttclid=2&dclid=3&igshid=4", "https://example.com/story"),
        ("https://example.com/story?li_fat_id=5&spm=6&ref_src=8&ref_url=9", "https://example.com/story"),
        ("https://example.com/story?pk_campaign=x&pk_kwd=y&piwik_kwd=z&matomo_campaign=w", "https://example.com/story"),
        ("https://example.com/story?", "https://example.com/story"),
        ("https://example.com/story?&&utm_source=x&", "https://example.com/story"),
        ("https://example.com/story?b=2&a=1&utm_campaign=x", "https://example.com/story?a=1&b=2"),
        ("https://example.com/story?tag=b&tag=a", "https://example.com/story?tag=b&tag=a"),
        ("https://example.com/story?tag=b&%74ag=a", "https://example.com/story?tag=b&tag=a"),
        ("https://example.com/story?%74ag=b&tag=a", "https://example.com/story?tag=b&tag=a"),
        ("https://example.com/story?tag=a&b=2&tag=c", "https://example.com/story?b=2&tag=a&tag=c"),
        ("https://example.com/story?flag&empty=", "https://example.com/story?empty=&flag"),
        ("https://example.com/search?q=aurora+v2.4+upgrade&page=2", "https://example.com/search?page=2&q=aurora+v2.4+upgrade"),
        ("https://example.com/%7euser?q=%7E&r=%2f&s=%2F", "https://example.com/~user?q=~&r=%2F&s=%2F"),
        ("https://example.com/a/../b", "https://example.com/b"),
        ("https://example.com/a/./b/../../c/", "https://example.com/c/"),
        ("https://example.com/a/%2e%2e/b", "https://example.com/b"),
        ("https://example.com/a/b/..", "https://example.com/a/"),
        ("https://example.com/a/b/.", "https://example.com/a/b/"),
        ("https://example.com/../a", "https://example.com/a"),
        ("https://example.com/..", "https://example.com/"),
        ("https://example.com/.", "https://example.com/"),
        ("https://example.com/a//b/../c", "https://example.com/a//c"),
        ("https://example.com/%E4%B8%AD/%e6%96%87", "https://example.com/%E4%B8%AD/%E6%96%87"),
    ],
)
def test_canonicalize_url_rules(raw: str, expected: str) -> None:
    assert canonicalize_url(raw) == expected
    assert try_canonicalize_url(raw) == expected
    assert canonicalize_url(expected) == expected  # idempotent


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not-a-url",
        "//example.com/story",
        "ftp://example.com/file",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/plain,hi",
        "https://user:secret@example.com/x",
        "https://example.com@evil.invalid/x",
        "https://example.com:0/x",
        "https://example.com:65536/x",
        "https://example.com:/x",
        "https://-bad.example.com/x",
        "https://bad-.example.com/x",
        "https://example..com/x",
        "https://example.com../x",
        "https://example.com\\@evil.invalid/x",
        "https://example.com/a b",
        "https://example.com/a\n",
        "https://%65xample.com/x",
        "https://[::::]/x",
        "https://example.com/%zz",
        "https://example.com/trailing%",
        "https://example.com/?q=%2",
        "h" * 2100,
        "https://example.com/\ud800",
    ],
)
def test_invalid_or_non_groupable_urls_rejected(url: str) -> None:
    with pytest.raises(InvestigationRelationError):
        canonicalize_url(url)
    assert try_canonicalize_url(url) is None
    assert try_canonicalize_url(None) is None
    assert try_canonicalize_url(123) is None


def test_url_normalization_preserves_semantic_differences() -> None:
    base = canonicalize_url("https://example.com/story?id=1")
    assert canonicalize_url("http://example.com/story?id=1") != base
    assert canonicalize_url("https://www.example.com/story?id=1") != base
    assert canonicalize_url("https://example.com/Story?id=1") != base
    assert canonicalize_url("https://example.com:8443/story?id=1") != base
    assert canonicalize_url("https://example.com/story?id=2") != base
    assert canonicalize_url("https://example.com/story?id=1&page=2") != base
    assert canonicalize_url("https://example.com/story?tag=a&tag=b") != canonicalize_url(
        "https://example.com/story?tag=b&tag=a"
    )
    assert canonicalize_url("https://example.com/story?flag") != canonicalize_url(
        "https://example.com/story?flag="
    )
    # Generic keys with semantic meaning are never stripped or collapsed.
    assert canonicalize_url("https://example.com/story?ref=101") != canonicalize_url(
        "https://example.com/story?ref=202"
    )
    assert canonicalize_url("https://example.com/story?mc_version=2") == (
        "https://example.com/story?mc_version=2"
    )
    assert canonicalize_url("https://example.com/story?pk_id=9") == (
        "https://example.com/story?pk_id=9"
    )
    assert canonicalize_url("https://example.com/story?source=press") == (
        "https://example.com/story?source=press"
    )
    # Reserved escapes are not decoded into delimiters.
    assert canonicalize_url("https://example.com/a%2Fb") != canonicalize_url(
        "https://example.com/a/b"
    )


def test_tracking_param_matching_is_explicit() -> None:
    assert is_tracking_param("utm_source")
    assert is_tracking_param("UTM_CAMPAIGN")
    assert is_tracking_param("%75tm_source")
    assert is_tracking_param("mc_eid")
    assert is_tracking_param("pk_campaign")
    assert not is_tracking_param("ref")
    assert not is_tracking_param("mc_version")
    assert not is_tracking_param("pk_id")
    assert not is_tracking_param("source")
    assert not is_tracking_param("utm")
    assert not is_tracking_param("id")
    for name in TRACKING_QUERY_PARAMS:
        assert is_tracking_param(name.upper())
    for prefix in TRACKING_QUERY_PREFIXES:
        assert is_tracking_param(prefix + "anything")
    assert DEFAULT_PORTS == {"http": 80, "https": 443}


def test_module_imports_no_network_stack() -> None:
    text = MODULE_PATH.read_text(encoding="utf-8")
    for banned in ("socket", "urllib", "requests", "httpx", "aiohttp", "http.client", "ssl"):
        assert f"import {banned}" not in text and f"from {banned}" not in text


def test_url_module_stays_offline_in_fresh_interpreter() -> None:
    repo_root = pathlib.Path(__file__).parent.parent
    code = (
        "import sys\n"
        "class _Blocker:\n"
        "    BANNED = {'socket', 'urllib', 'requests', 'httpx', 'urllib3', 'aiohttp', 'ssl'}\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname.split('.')[0] in self.BANNED:\n"
        "            raise ImportError('network import blocked: ' + fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Blocker()); "
        "from trustforge.investigation_url import canonicalize_url; "
        "assert 'socket' not in sys.modules and 'urllib' not in sys.modules; "
        "print(canonicalize_url('HTTPS://Example.COM:443/a/../%7Euser?utm_source=x'))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        env={"PYTHONPATH": str(repo_root / "src"), "PATH": "/usr/bin:/bin"},
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "https://example.com/~user" in result.stdout
