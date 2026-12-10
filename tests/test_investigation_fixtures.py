"""Investigation Mode I2 deterministic source/archive fixture tests (#1459).

Acceptance criteria covered:
- six fixture categories (live original, official mirror, search/RSS index
  metadata, archive snapshot, secondary quotation, unresolved/deleted) load
  deterministically with snapshot metadata, sha256 hash, retrieval method,
  availability, retrieved_at, and evidence level verified;
- repeated and cross-process loads are byte-identical (canonical JSON);
- pure in-memory boundary API for I3 (#1460) and I4 (#1461): all file IO is
  confined to ``load_fixture_bundle``;
- tests never touch the network: an autouse socket/DNS guard blocks live calls,
  and a fresh-interpreter test blocks network imports entirely.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import pathlib
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import replace
from typing import Any

import pytest

from trustforge import investigation_fixtures as fixtures_mod
from trustforge.investigation_contract import (
    Claim,
    Evidence,
    InvestigationContractError,
    InvestigationReport,
    InvestigationRequest,
    SourceRelation,
    SourceSnapshot,
)
from trustforge.investigation_fixtures import (
    FIXTURE_BUNDLE_SCHEMA,
    FIXTURE_CATEGORIES,
    FIXTURE_CATEGORY_RULES,
    RECOVERY_LADDER_ORDER,
    FixtureBundle,
    InvestigationFixtureError,
    SourceFixture,
    load_fixture_bundle,
    parse_fixture_bundle,
    sha256_digest,
    validate_source_url,
)

FIXTURE_DIR = pathlib.Path(__file__).parent / "fixtures" / "investigation"
GOLDEN_BUNDLE = FIXTURE_DIR / "source_fixtures_v1.json"
MODULE_PATH = (
    pathlib.Path(__file__).parent.parent / "src" / "trustforge" / "investigation_fixtures.py"
)

EXCERPT = "The Aurora Protocol v2.4 upgrade activates on 2026-10-15T00:00:00Z at block 8,400,000."
LIVE_URL = "https://aurora.fixture.invalid/announcements/2026-09-25-upgrade"
ARTIFACT_DIGEST = "sha256:" + "12" * 32


# ---------------------------------------------------------------------------
# Offline guard: any real socket / DNS / urllib call fails immediately
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network access is forbidden in investigation fixture tests")

    for attr in ("connect", "connect_ex", "sendto", "sendmsg"):
        if hasattr(socket.socket, attr):
            monkeypatch.setattr(socket.socket, attr, _forbidden)
    for attr in (
        "create_connection",
        "getaddrinfo",
        "gethostbyname",
        "gethostbyname_ex",
        "getnameinfo",
    ):
        monkeypatch.setattr(socket, attr, _forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden)


def test_network_guard_blocks_socket_dns_and_urlopen() -> None:
    with pytest.raises(AssertionError, match="network access is forbidden"):
        socket.getaddrinfo("aurora.fixture.invalid", 443)
    with pytest.raises(AssertionError, match="network access is forbidden"):
        socket.create_connection(("aurora.fixture.invalid", 443), timeout=0.01)
    with pytest.raises(AssertionError, match="network access is forbidden"):
        socket.socket().connect(("192.0.2.1", 443))
    with pytest.raises(AssertionError, match="network access is forbidden"):
        urllib.request.urlopen(LIVE_URL, timeout=0.01)


def test_module_imports_no_network_stack() -> None:
    text = MODULE_PATH.read_text(encoding="utf-8")
    for banned in ("socket", "urllib", "requests", "httpx", "aiohttp", "http.client", "ssl"):
        assert f"import {banned}" not in text and f"from {banned}" not in text


def test_load_and_validate_stay_offline_in_fresh_interpreter() -> None:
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
        "from trustforge.investigation_fixtures import load_fixture_bundle; "
        f"b = load_fixture_bundle({str(GOLDEN_BUNDLE)!r}, require_full_coverage=True); "
        "assert 'socket' not in sys.modules and 'urllib' not in sys.modules; "
        "print('DIGEST=' + __import__('hashlib').sha256(b.to_canonical_bytes()).hexdigest()); "
        "print('ORDER=' + ','.join(f.fixture_id for f in b.recovery_candidates()))"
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
    bundle = load_fixture_bundle(GOLDEN_BUNDLE, require_full_coverage=True)
    expected_digest = sha256_digest(bundle.to_canonical_bytes()).split(":", 1)[1]
    expected_order = ",".join(f.fixture_id for f in bundle.recovery_candidates())
    assert f"DIGEST={expected_digest}" in result.stdout
    assert f"ORDER={expected_order}" in result.stdout


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _golden() -> FixtureBundle:
    return load_fixture_bundle(GOLDEN_BUNDLE, require_full_coverage=True)


def _request() -> InvestigationRequest:
    return InvestigationRequest(
        request_id="req-i2-test",
        subject="Aurora Protocol v2.4 upgrade",
        question="When does v2.4 activate?",
        created_at="2026-09-26T01:00:00Z",
    )


def _fixture_dict(fixture_id: str = "fix-live-original") -> dict[str, Any]:
    return _golden().get(fixture_id).to_dict()


def _make_fixture(fixture_id: str = "fix-live-original", **overrides: Any) -> SourceFixture:
    data = _fixture_dict(fixture_id)
    data.update(overrides)
    return SourceFixture.from_dict(data)


def _copy_bundle_tree(tmp_path: pathlib.Path) -> pathlib.Path:
    target = tmp_path / "investigation"
    shutil.copytree(FIXTURE_DIR, target, ignore=shutil.ignore_patterns("report_v1_golden.json"))
    return target / "source_fixtures_v1.json"


# ---------------------------------------------------------------------------
# Acceptance: six reproducible categories + metadata/hash/time/level checks
# ---------------------------------------------------------------------------


def test_golden_bundle_round_trips_byte_identical() -> None:
    raw = GOLDEN_BUNDLE.read_bytes().strip()
    bundle = parse_fixture_bundle(raw)
    assert bundle.to_canonical_bytes() == raw
    loaded = _golden()
    assert loaded.to_canonical_bytes() == raw
    assert FixtureBundle.from_dict(loaded.to_dict()).to_canonical_bytes() == raw


def test_six_categories_covered_with_expected_i1_mapping() -> None:
    bundle = _golden()
    assert set(FIXTURE_CATEGORIES) == set(FIXTURE_CATEGORY_RULES)
    assert bundle.missing_categories == ()
    assert bundle.covered_categories == set(FIXTURE_CATEGORIES)

    expected = {
        "live_original": ("live_http", "available", "primary", "E3"),
        "official_mirror": ("official_mirror", "available", "primary", "E3"),
        "index_metadata": ("rss_feed", "metadata_only", "tertiary", "E1"),
        "archive_snapshot": ("web_archive", "available", "primary", "E3"),
        "secondary_quotation": ("secondary_quote", "available", "secondary", "E1"),
        "unresolved_source": ("unresolved", "deleted", None, "E0"),
    }
    for category, (method, availability, kind, level) in expected.items():
        fixture = bundle.by_category(category)[0]
        assert fixture.retrieval_method == method
        assert fixture.availability == availability
        assert fixture.evidence_level == level
        assert (fixture.snapshot.kind if fixture.snapshot else None) == kind
        assert validate_source_url(fixture.requested_url) == fixture.requested_url
        assert fixture.retrieved_at.endswith("Z")

    # Both RSS and search index metadata variants are represented.
    index_methods = {f.retrieval_method for f in bundle.by_category("index_metadata")}
    assert index_methods == {"rss_feed", "search_index"}
    # Both deleted (410) and transport-unresolved states are represented.
    unresolved_states = {f.availability for f in bundle.by_category("unresolved_source")}
    assert unresolved_states == {"deleted", "unresolved"}


def test_every_captured_fixture_hash_binds_payload_and_snapshot() -> None:
    bundle = _golden()
    for fixture in bundle.fixtures:
        if fixture.snapshot is None:
            assert fixture.evidence_level == "E0"
            assert fixture.content_sha256 == ""
            assert fixture.failure_reason
            continue
        assert fixture.has_verified_payload
        assert fixture.content_sha256.startswith("sha256:")
        assert len(fixture.content_sha256) == len("sha256:") + 64
        assert sha256_digest(fixture.payload) == fixture.content_sha256
        assert fixture.snapshot.content_hash == fixture.content_sha256
        assert fixture.snapshot.uri == fixture.requested_url
        assert fixture.snapshot.captured_at == fixture.retrieved_at
        assert fixture.snapshot.excerpt.encode("utf-8") in fixture.payload


def test_mirror_and_archive_preserve_live_original_bytes() -> None:
    bundle = _golden()
    live_hash = bundle.get("fix-live-original").content_sha256
    assert bundle.get("fix-official-mirror").content_sha256 == live_hash
    assert bundle.get("fix-archive-snapshot").content_sha256 == live_hash
    assert bundle.get("fix-secondary-quote").content_sha256 != live_hash
    assert bundle.get("fix-official-mirror").canonical_url == LIVE_URL
    assert bundle.get("fix-archive-snapshot").archived_at == "2026-09-25T09:00:00Z"


# ---------------------------------------------------------------------------
# Acceptance: rerun determinism (in-process + cross-process hash seeds)
# ---------------------------------------------------------------------------


def test_repeated_loads_are_byte_identical() -> None:
    first = _golden()
    for _ in range(5):
        again = _golden()
        assert again == first
        assert again.to_canonical_bytes() == first.to_canonical_bytes()
        assert [f.content_sha256 for f in again.fixtures] == [
            f.content_sha256 for f in first.fixtures
        ]


def test_canonical_bytes_stable_across_hash_seeds_and_input_order() -> None:
    bundle = _golden()
    # to_dict() sorts fixtures by fixture_id and relations by relation_id, so
    # canonical bytes are independent of input collection order.
    reversed_bundle = replace(
        bundle,
        fixtures=tuple(reversed(bundle.fixtures)),
        relations=tuple(reversed(bundle.relations)),
    )
    assert reversed_bundle.to_canonical_bytes() == bundle.to_canonical_bytes()
    assert FixtureBundle.from_canonical_bytes(reversed_bundle.to_canonical_bytes()) == (
        FixtureBundle.from_canonical_bytes(bundle.to_canonical_bytes())
    )

    repo_root = pathlib.Path(__file__).parent.parent
    code = (
        "from trustforge.investigation_fixtures import load_fixture_bundle, sha256_digest; "
        f"b = load_fixture_bundle({str(GOLDEN_BUNDLE)!r}); "
        "print(sha256_digest(b.to_canonical_bytes())); "
        "print(','.join(f.fixture_id for f in b.recovery_candidates()))"
    )
    outputs = []
    for seed in ("0", "1", "424242"):
        env = {
            "PYTHONPATH": str(repo_root / "src"),
            "PATH": "/usr/bin:/bin",
            "PYTHONHASHSEED": seed,
        }
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            cwd=str(repo_root),
            env=env,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        outputs.append(result.stdout)
    assert len(set(outputs)) == 1
    expected = (
        f"{sha256_digest(bundle.to_canonical_bytes())}\n"
        f"{','.join(f.fixture_id for f in bundle.recovery_candidates())}\n"
    )
    assert outputs[0] == expected


def test_recovery_candidates_follow_fixed_ladder_order() -> None:
    bundle = replace(_golden(), fixtures=tuple(reversed(_golden().fixtures)))
    ordered = bundle.recovery_candidates()
    assert list(dict.fromkeys(f.category for f in ordered)) == list(RECOVERY_LADDER_ORDER)
    assert [f.fixture_id for f in ordered[:2]] == ["fix-live-original", "fix-official-mirror"]
    available = bundle.available_fixtures()
    assert len(available) == 7
    assert all(f.category != "unresolved_source" for f in available)


# ---------------------------------------------------------------------------
# Field validation: URL, sha256, ISO-8601 UTC, availability, evidence level
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not-a-url",
        "ftp://example.invalid/file",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/plain,hello",
        "HTTPS://example.invalid/x",
        "https://user:secret@example.invalid/x",
        "https://example.invalid:0/x",
        "https://example.invalid:99999/x",
        "https://example.invalid:/x",
        "https://-bad.invalid/x",
        "https://bad-.invalid/x",
        "https://example..invalid/x",
        "https://exa mple.invalid/x",
        "https://example.invalid/path\n",
        "https:///missing-host",
        "https://[::::]/x",
        "https://[12345::1]/x",
        "https://[1.2.3.4]/x",
        "https://[deadbeef]/x",
        "https://example.invalid/\ud800",
        "h" * 2100,
    ],
)
def test_invalid_urls_rejected(url: str) -> None:
    with pytest.raises(InvestigationFixtureError):
        validate_source_url(url)
    with pytest.raises(InvestigationFixtureError):
        _make_fixture(requested_url=url)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid",
        "http://example.invalid:8080/path?a=1&b=2#section",
        "https://[2001:db8::1]:8443/ipv6",
        "https://[::1]/loopback",
        "https://[::ffff:192.0.2.1]/mapped",
    ],
)
def test_valid_urls_accepted(url: str) -> None:
    assert validate_source_url(url) == url


@pytest.mark.parametrize(
    "digest",
    [
        "",
        "sha256:abcd",
        "md5:" + "ab" * 16,
        "sha256:" + "AB" * 32,
        "sha256:" + "gg" * 32,
        "sha256:" + "00" * 32,
    ],
)
def test_invalid_or_mismatched_hashes_rejected(digest: str) -> None:
    with pytest.raises(InvestigationFixtureError):
        _make_fixture(content_sha256=digest)


def test_tampered_payload_and_missing_excerpt_rejected(tmp_path: pathlib.Path) -> None:
    fixture = _golden().get("fix-live-original")
    with pytest.raises(InvestigationFixtureError, match="sha256 mismatch"):
        fixture.with_payload(fixture.payload + b" ")
    with pytest.raises(InvestigationFixtureError, match="1..1048576 bytes"):
        fixture.with_payload(b"")
    with pytest.raises(InvestigationFixtureError, match="1..1048576 bytes"):
        fixture.with_payload(b"x" * (1_048_576 + 1))
    with pytest.raises(InvestigationFixtureError, match="payload must be bytes"):
        sha256_digest("not-bytes")  # type: ignore[arg-type]

    bundle_path = _copy_bundle_tree(tmp_path)
    payload_path = bundle_path.parent / "sources" / "live_original.html"
    payload_path.write_bytes(payload_path.read_bytes().replace(b"8,400,000", b"8,400,001"))
    with pytest.raises(InvestigationFixtureError, match="sha256 mismatch"):
        load_fixture_bundle(bundle_path)


def test_excerpt_absent_from_hashed_payload_rejected() -> None:
    payload = b"<html><body>completely different text</body></html>"
    digest = sha256_digest(payload)
    snap_data = _fixture_dict()["snapshot"]
    snap_data["content_hash"] = digest
    snap_data["excerpt"] = EXCERPT
    with pytest.raises(InvestigationFixtureError, match="does not occur verbatim"):
        _make_fixture(content_sha256=digest, snapshot=snap_data).with_payload(payload)


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-09-26 00:00:00Z",
        "2026-09-26T00:00:00+00:00",
        "2026-09-26T00:00:00",
        "2026-02-30T00:00:00Z",
        "2026-13-01T00:00:00Z",
        "2026-9-6T00:00:00Z",
        "2026-09-2\u0666T00:00:00Z",
        "\u0662\u0660\u0662\u0666-09-26T00:00:00Z",
        "2026-09-26T00:00:0\u06f0Z",
    ],
)
def test_invalid_retrieved_at_rejected(timestamp: str) -> None:
    with pytest.raises(InvestigationFixtureError):
        _make_fixture(retrieved_at=timestamp)


def test_snapshot_uri_and_captured_at_must_match_fixture() -> None:
    snap = _fixture_dict()["snapshot"]
    snap["uri"] = "https://aurora.fixture.invalid/other"
    with pytest.raises(InvestigationFixtureError, match="snapshot.uri"):
        _make_fixture(snapshot=snap)

    snap = _fixture_dict()["snapshot"]
    snap["captured_at"] = "2026-09-26T00:00:01Z"
    with pytest.raises(InvestigationFixtureError, match="snapshot.captured_at"):
        _make_fixture(snapshot=snap)


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"retrieval_method": "web_archive"}, "retrieval_method"),
        ({"availability": "metadata_only", "evidence_level": "E1"}, "availability"),
        ({"evidence_level": "E2"}, "evidence_level"),
        ({"evidence_level": "E4"}, "evidence_level"),
        ({"evidence_level": "E1"}, "supports standalone E3"),
        ({"http_status": 404}, "2xx"),
        ({"http_status": True}, "http_status"),
        ({"http_status": "200"}, "http_status"),
        ({"content_file": "../escape.html"}, "inside the bundle"),
        ({"content_file": "/abs/path.html"}, "inside the bundle"),
        ({"content_file": "sources/./x.html"}, "inside the bundle"),
        ({"content_file": "sources\\x.html"}, "unsafe content_file"),
        ({"content_type": ""}, "content_type"),
        ({"failure_reason": "unexpected"}, "failure_reason"),
        ({"archived_at": "2026-09-25T09:00:00Z"}, "only valid for archive_snapshot"),
    ],
)
def test_captured_fixture_invariant_violations_rejected(
    overrides: dict[str, Any], match: str
) -> None:
    with pytest.raises(InvestigationFixtureError, match=match):
        _make_fixture(**overrides)


def test_category_specific_rules_enforced() -> None:
    # Mirror requires explicit canonical_url different from requested_url.
    with pytest.raises(InvestigationFixtureError, match="explicit canonical_url"):
        _make_fixture(
            "fix-official-mirror",
            category="official_mirror",
            retrieval_method="official_mirror",
            requested_url="https://mirror.aurora-fixture.invalid/x",
            canonical_url="",
            snapshot={
                **_fixture_dict("fix-official-mirror")["snapshot"],
                "uri": "https://mirror.aurora-fixture.invalid/x",
            },
        )
    with pytest.raises(InvestigationFixtureError, match="must differ"):
        _make_fixture(
            "fix-official-mirror",
            category="official_mirror",
            retrieval_method="official_mirror",
            requested_url=LIVE_URL,
            canonical_url=LIVE_URL,
            snapshot={**_fixture_dict("fix-official-mirror")["snapshot"], "uri": LIVE_URL},
        )

    # Index metadata must stay tertiary + metadata_only + E1, never E3.
    rss = _fixture_dict("fix-index-rss")
    with pytest.raises(InvestigationFixtureError, match="availability"):
        SourceFixture.from_dict({**rss, "availability": "available"})
    with pytest.raises(InvestigationFixtureError, match="supports standalone E1"):
        SourceFixture.from_dict({**rss, "evidence_level": "E3"})
    with pytest.raises(InvestigationFixtureError, match="http_status=200"):
        SourceFixture.from_dict({**rss, "http_status": 204})

    # Archive requires archived_at <= retrieved_at and distinct canonical_url.
    archive = _fixture_dict("fix-archive-snapshot")
    with pytest.raises(InvestigationFixtureError, match="archived_at"):
        SourceFixture.from_dict({**archive, "archived_at": ""})
    with pytest.raises(InvestigationFixtureError, match="must not be after"):
        SourceFixture.from_dict({**archive, "archived_at": "2026-09-27T00:00:00Z"})
    with pytest.raises(InvestigationFixtureError, match="must differ"):
        SourceFixture.from_dict({**archive, "canonical_url": archive["requested_url"]})

    # A secondary-kind archive capture is valid at E1 (not E3).
    sec_archive = SourceFixture.from_dict(
        {
            **archive,
            "evidence_level": "E1",
            "snapshot": {**archive["snapshot"], "kind": "secondary"},
        }
    )
    assert sec_archive.evidence_level == "E1"


def test_unresolved_fixture_invariants_enforced() -> None:
    deleted = _fixture_dict("fix-unresolved-deleted")
    assert SourceFixture.from_dict(deleted).to_evidence(
        evidence_id="ev-e0", claim_id="c-1"
    ).level == "E0"

    with pytest.raises(InvestigationFixtureError, match="failure_reason"):
        SourceFixture.from_dict({**deleted, "failure_reason": ""})
    with pytest.raises(InvestigationFixtureError, match="404 or 410"):
        SourceFixture.from_dict({**deleted, "http_status": 500})
    with pytest.raises(InvestigationFixtureError, match="http_status=None"):
        SourceFixture.from_dict({**deleted, "availability": "unresolved"})
    with pytest.raises(InvestigationFixtureError, match="must be E0"):
        SourceFixture.from_dict({**deleted, "evidence_level": "E1"})
    with pytest.raises(InvestigationFixtureError, match="must not declare"):
        SourceFixture.from_dict({**deleted, "content_file": "sources/live_original.html"})
    with pytest.raises(InvestigationFixtureError, match="must not carry"):
        SourceFixture.from_dict(
            {**deleted, "snapshot": _fixture_dict("fix-live-original")["snapshot"]}
        )
    with pytest.raises(InvestigationFixtureError, match="must not carry"):
        SourceFixture.from_dict(deleted).with_payload(b"tombstone body")


def test_unknown_and_missing_fields_and_bad_shapes_rejected() -> None:
    raw = json.loads(GOLDEN_BUNDLE.read_text(encoding="utf-8"))
    with pytest.raises(InvestigationFixtureError, match="unknown fields"):
        FixtureBundle.from_dict({**raw, "extra": 1})
    with pytest.raises(InvestigationFixtureError, match="schema"):
        FixtureBundle.from_dict({**raw, "schema": "trustforge.investigation.fixtures/v0"})
    with pytest.raises(InvestigationFixtureError, match="missing field"):
        FixtureBundle.from_dict({k: v for k, v in raw.items() if k != "fixtures"})
    with pytest.raises(InvestigationFixtureError, match="list of objects"):
        FixtureBundle.from_dict({**raw, "fixtures": None})
    with pytest.raises(InvestigationFixtureError, match="list of objects"):
        FixtureBundle.from_dict({**raw, "fixtures": "fix-live-original"})
    with pytest.raises(InvestigationFixtureError, match="unknown fields"):
        SourceFixture.from_dict({**_fixture_dict(), "payload": "inline"})
    with pytest.raises(InvestigationFixtureError, match="JSON object or null"):
        SourceFixture.from_dict({**_fixture_dict(), "snapshot": "snap-live-original"})
    with pytest.raises(InvestigationFixtureError, match="not valid JSON"):
        FixtureBundle.from_canonical_bytes(b"{not json")
    with pytest.raises(InvestigationFixtureError, match="JSON object"):
        FixtureBundle.from_canonical_bytes(b"[1, 2, 3]")
    with pytest.raises(InvestigationFixtureError, match="size limit"):
        FixtureBundle.from_canonical_bytes(b" " * (4_194_305))


# ---------------------------------------------------------------------------
# Bundle integrity + loader path safety (all file IO stays in loader)
# ---------------------------------------------------------------------------


def test_bundle_rejects_duplicate_ids_and_bad_relations() -> None:
    bundle = _golden()
    live = bundle.get("fix-live-original")
    with pytest.raises(InvestigationFixtureError, match="duplicate fixture_id"):
        replace(bundle, fixtures=(live, live))
    other = replace(
        live, fixture_id="fix-live-copy", snapshot=replace(live.snapshot, source_id="src-copy")
    )
    with pytest.raises(InvestigationFixtureError, match="duplicate snapshot_id"):
        replace(bundle, fixtures=(live, other))
    with pytest.raises(InvestigationFixtureError, match="self-loop"):
        replace(
            bundle,
            relations=(
                SourceRelation(
                    relation_id="rel-self",
                    from_snapshot="snap-live-original",
                    to_snapshot="snap-live-original",
                    relation="corroborates",
                ),
            ),
        )
    with pytest.raises(InvestigationFixtureError, match="unknown snapshot"):
        replace(
            bundle,
            relations=(
                SourceRelation(
                    relation_id="rel-dangling",
                    from_snapshot="snap-live-original",
                    to_snapshot="snap-missing",
                    relation="corroborates",
                ),
            ),
        )
    with pytest.raises(InvestigationFixtureError, match="unknown fixture_id"):
        bundle.get("fix-absent")
    with pytest.raises(InvestigationFixtureError, match="category"):
        bundle.by_category("not-a-category")
    with pytest.raises(InvestigationFixtureError, match="missing categories"):
        FixtureBundle(
            bundle_id="bundle-partial",
            description="partial",
            created_at="2026-09-26T01:00:00Z",
            fixtures=(live,),
        ).require_full_coverage()


def test_loader_rejects_missing_symlink_traversal_and_oversized_files(
    tmp_path: pathlib.Path,
) -> None:
    with pytest.raises(InvestigationFixtureError, match="not a regular file"):
        load_fixture_bundle(tmp_path / "missing.json")
    with pytest.raises(InvestigationFixtureError, match="not a regular file"):
        load_fixture_bundle(tmp_path)

    real_bundle = _copy_bundle_tree(tmp_path / "real")
    link_bundle = tmp_path / "link.json"
    link_bundle.symlink_to(real_bundle)
    with pytest.raises(InvestigationFixtureError, match="not a regular file"):
        load_fixture_bundle(link_bundle)

    # Missing payload file
    missing_tree = _copy_bundle_tree(tmp_path / "missing-payload")
    (missing_tree.parent / "sources" / "index_rss.xml").unlink()
    with pytest.raises(InvestigationFixtureError, match="payload file not found"):
        load_fixture_bundle(missing_tree)

    # Symlink payload (even pointing inside the bundle) is rejected.
    link_tree = _copy_bundle_tree(tmp_path / "link-payload")
    rss_path = link_tree.parent / "sources" / "index_rss.xml"
    rss_bytes = rss_path.read_bytes()
    rss_path.unlink()
    rss_path.symlink_to(link_tree.parent / "sources" / "index_search.json")
    with pytest.raises(InvestigationFixtureError, match="must not be a symlink"):
        load_fixture_bundle(link_tree)
    assert rss_bytes

    # Traversal payload escaping the bundle directory is rejected.
    escape_tree = _copy_bundle_tree(tmp_path / "escape")
    outside = tmp_path / "outside.html"
    outside.write_bytes(b"outside")
    data = json.loads(escape_tree.read_text(encoding="utf-8"))
    data["fixtures"][0]["content_file"] = "../outside.html"
    escape_tree.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(InvestigationFixtureError, match="inside the bundle"):
        load_fixture_bundle(escape_tree)

    # Intermediate directory symlink escaping the bundle root is rejected.
    dir_link_tree = _copy_bundle_tree(tmp_path / "dir-link")
    outside_dir = tmp_path / "outside-sources"
    shutil.copytree(dir_link_tree.parent / "sources", outside_dir)
    shutil.rmtree(dir_link_tree.parent / "sources")
    (dir_link_tree.parent / "sources").symlink_to(outside_dir, target_is_directory=True)
    with pytest.raises(InvestigationFixtureError, match="escapes bundle directory"):
        load_fixture_bundle(dir_link_tree)

    # Oversized payload file is rejected before reading into memory.
    big_tree = _copy_bundle_tree(tmp_path / "oversized")
    with (big_tree.parent / "sources" / "live_original.html").open("wb") as fh:
        fh.truncate(1_048_577)
    with pytest.raises(InvestigationFixtureError, match="payload exceeds size limit"):
        load_fixture_bundle(big_tree)


def test_pure_boundary_api_performs_no_file_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = GOLDEN_BUNDLE.read_bytes().strip()
    bundle = _golden()
    live = bundle.get("fix-live-original")
    payload = live.payload

    def _no_io(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("file IO outside load_fixture_bundle")

    for method in ("read_bytes", "read_text", "open", "stat", "is_file"):
        monkeypatch.setattr(pathlib.Path, method, _no_io)
    monkeypatch.setattr(builtins, "open", _no_io)

    parsed = parse_fixture_bundle(raw)
    assert parsed.to_canonical_bytes() == raw
    assert parsed.get("fix-live-original").with_payload(payload).has_verified_payload
    assert parsed.recovery_candidates()[0].fixture_id == "fix-live-original"
    ev = parsed.get("fix-live-original").with_payload(payload).to_evidence(
        evidence_id="ev-1", claim_id="c-1"
    )
    report = bundle.to_report(
        report_id="r-pure",
        investigation_id="inv-pure",
        request=_request(),
        claims=(
            Claim(
                claim_id="c-1",
                investigation_id="inv-pure",
                text="t",
                status="verified",
                evidence_ids=("ev-1",),
            ),
        ),
        evidences=(ev,),
        generated_at="2026-09-26T01:00:00Z",
    )
    assert report.to_canonical_bytes()


# ---------------------------------------------------------------------------
# I1 integration: evidence levels E0-E4 + anti-inflation source groups
# ---------------------------------------------------------------------------


def test_to_evidence_requires_verified_payload_for_sourced_levels() -> None:
    parsed = parse_fixture_bundle(GOLDEN_BUNDLE.read_bytes())
    with pytest.raises(InvestigationFixtureError, match="must be loaded and verified"):
        parsed.get("fix-live-original").to_evidence(evidence_id="ev-x", claim_id="c-x")
    e0 = parsed.get("fix-unresolved-deleted").to_evidence(evidence_id="ev-0", claim_id="c-0")
    assert e0.level == "E0" and e0.snapshot_ids == ()


def test_full_report_supports_e0_through_e4() -> None:
    bundle = _golden()
    e3 = bundle.get("fix-live-original").to_evidence(
        evidence_id="ev-e3", claim_id="c-e3", note="primary notice"
    )
    e2 = Evidence(
        evidence_id="ev-e2",
        claim_id="c-e2",
        level="E2",
        snapshot_ids=("snap-secondary-quote", "snap-secondary-corroboration"),
        independence="independent",
        note="independent outlet report and validator telemetry both attest 2026-10-15T00:00:00Z",
    )
    e1 = bundle.get("fix-index-rss").to_evidence(evidence_id="ev-e1", claim_id="c-e1")
    e0 = bundle.get("fix-unresolved-deleted").to_evidence(evidence_id="ev-e0", claim_id="c-e0")
    e4 = Evidence(
        evidence_id="ev-e4",
        claim_id="c-e4",
        level="E4",
        snapshot_ids=("snap-archive-snapshot",),
        reproduced_from=ARTIFACT_DIGEST,
        note="recomputed activation timestamp from raw chain config",
    )
    claims = (
        Claim(
            claim_id="c-e3", investigation_id="inv-i2", text="activation date",
            status="verified", evidence_ids=("ev-e3",),
        ),
        Claim(
            claim_id="c-e2", investigation_id="inv-i2",
            text="Aurora Protocol v2.4 upgrade activates on 2026-10-15T00:00:00Z",
            status="corroborated", evidence_ids=("ev-e2",),
        ),
        Claim(
            claim_id="c-e1", investigation_id="inv-i2", text="rss snippet",
            status="unverified", evidence_ids=("ev-e1",),
        ),
        Claim(
            claim_id="c-e0", investigation_id="inv-i2", text="deleted notice",
            status="unverified", evidence_ids=("ev-e0",),
        ),
        Claim(
            claim_id="c-e4", investigation_id="inv-i2", text="reproduced timestamp",
            status="verified", evidence_ids=("ev-e4",),
        ),
    )
    report = bundle.to_report(
        report_id="report-i2",
        investigation_id="inv-i2",
        request=_request(),
        claims=claims,
        evidences=(e3, e2, e1, e0, e4),
        generated_at="2026-09-26T01:00:00Z",
        artifact_digests=(ARTIFACT_DIGEST,),
    )
    restored = InvestigationReport.from_canonical_bytes(report.to_canonical_bytes())
    assert restored == report
    assert report.unresolved_claim_ids() == ()
    expected_snap_order = [
        f.snapshot.snapshot_id
        for f in bundle.recovery_candidates()
        if f.snapshot is not None
    ]
    assert [s.snapshot_id for s in report.snapshots] == expected_snap_order
    assert "Independent telemetry confirms" in bundle.get(
        "fix-secondary-corroboration"
    ).snapshot.excerpt


@pytest.mark.parametrize(
    "derived_fixture_id",
    [
        "fix-official-mirror",
        "fix-archive-snapshot",
        "fix-index-rss",
        "fix-index-search",
        "fix-secondary-quote",
    ],
)
def test_derived_and_mirror_snapshots_cannot_e2_corroborate_live_original(
    derived_fixture_id: str,
) -> None:
    bundle = _golden()
    derived = bundle.get(derived_fixture_id)
    assert derived.snapshot is not None
    ev = Evidence(
        evidence_id="ev-fake-e2",
        claim_id="c-fake",
        level="E2",
        snapshot_ids=("snap-live-original", derived.snapshot.snapshot_id),
        independence="independent",
    )
    claim = Claim(
        claim_id="c-fake",
        investigation_id="inv-i2",
        text="inflated corroboration",
        status="corroborated",
        evidence_ids=("ev-fake-e2",),
    )
    with pytest.raises(InvestigationContractError, match="same source group"):
        bundle.to_report(
            report_id="r-fake",
            investigation_id="inv-i2",
            request=_request(),
            claims=(claim,),
            evidences=(ev,),
            generated_at="2026-09-26T01:00:00Z",
        )


def test_index_metadata_cannot_back_e3_and_unresolved_cannot_settle() -> None:
    bundle = _golden()
    rss = bundle.get("fix-index-rss")
    assert rss.snapshot is not None
    e3_fake = Evidence(
        evidence_id="ev-rss-e3",
        claim_id="c-rss",
        level="E3",
        snapshot_ids=(rss.snapshot.snapshot_id,),
    )
    claim = Claim(
        claim_id="c-rss",
        investigation_id="inv-i2",
        text="snippet treated as primary",
        status="verified",
        evidence_ids=("ev-rss-e3",),
    )
    with pytest.raises(InvestigationContractError, match="kind 'primary'"):
        bundle.to_report(
            report_id="r-rss",
            investigation_id="inv-i2",
            request=_request(),
            claims=(claim,),
            evidences=(e3_fake,),
            generated_at="2026-09-26T01:00:00Z",
        )

    e0 = bundle.get("fix-unresolved-deleted").to_evidence(evidence_id="ev-0", claim_id="c-del")
    bad_claim = Claim(
        claim_id="c-del",
        investigation_id="inv-i2",
        text="deleted source refuted",
        status="refuted",
        evidence_ids=("ev-0",),
    )
    with pytest.raises(InvestigationContractError, match="status 'refuted'"):
        bundle.to_report(
            report_id="r-del",
            investigation_id="inv-i2",
            request=_request(),
            claims=(bad_claim,),
            evidences=(e0,),
            generated_at="2026-09-26T01:00:00Z",
        )


def test_contradiction_forces_unresolved_not_verified() -> None:
    bundle = _golden()
    contradictory = SourceFixture(
        fixture_id="fix-contradicting-quote",
        category="secondary_quotation",
        retrieval_method="secondary_quote",
        availability="available",
        evidence_level="E1",
        requested_url="https://critique.fixture.invalid/aurora-delay",
        retrieved_at="2026-09-26T00:40:00Z",
        http_status=200,
        content_type="text/html; charset=utf-8",
        content_file="sources/contradiction.html",
        content_sha256=sha256_digest(b"<p>Activation delayed to November.</p>"),
        snapshot=SourceSnapshot(
            snapshot_id="snap-contradiction",
            source_id="src-critique",
            uri="https://critique.fixture.invalid/aurora-delay",
            captured_at="2026-09-26T00:40:00Z",
            content_hash=sha256_digest(b"<p>Activation delayed to November.</p>"),
            kind="secondary",
            excerpt="Activation delayed to November.",
        ),
    ).with_payload(b"<p>Activation delayed to November.</p>")
    bundle2 = replace(
        bundle,
        fixtures=bundle.fixtures + (contradictory,),
        relations=bundle.relations
        + (
            SourceRelation(
                relation_id="rel-contradicts",
                from_snapshot="snap-contradiction",
                to_snapshot="snap-live-original",
                relation="contradicts",
                independence="independent",
            ),
        ),
    )
    e3 = bundle2.get("fix-live-original").to_evidence(evidence_id="ev-hi", claim_id="c-ct")
    e1 = contradictory.to_evidence(evidence_id="ev-lo", claim_id="c-ct")
    settled = Claim(
        claim_id="c-ct",
        investigation_id="inv-i2",
        text="date is settled",
        status="verified",
        evidence_ids=("ev-hi", "ev-lo"),
    )
    with pytest.raises(InvestigationContractError, match="contradictory evidence"):
        bundle2.to_report(
            report_id="r-ct",
            investigation_id="inv-i2",
            request=_request(),
            claims=(settled,),
            evidences=(e3, e1),
            generated_at="2026-09-26T01:00:00Z",
        )
    unresolved = replace(settled, status="unresolved")
    report = bundle2.to_report(
        report_id="r-ct",
        investigation_id="inv-i2",
        request=_request(),
        claims=(unresolved,),
        evidences=(e3, e1),
        generated_at="2026-09-26T01:00:00Z",
    )
    assert report.unresolved_claim_ids() == ("c-ct",)


def test_to_report_rejects_unverified_payloads_and_bad_argument_shapes() -> None:
    parsed = parse_fixture_bundle(GOLDEN_BUNDLE.read_bytes())
    with pytest.raises(InvestigationFixtureError, match="unverified fixture payloads"):
        parsed.to_report(
            report_id="r-unverified",
            investigation_id="inv-i2",
            request=_request(),
            generated_at="2026-09-26T01:00:00Z",
        )
    bundle = _golden()
    with pytest.raises(InvestigationFixtureError, match="request must be"):
        bundle.to_report(
            report_id="r-bad",
            investigation_id="inv-i2",
            request={},  # type: ignore[arg-type]
            generated_at="2026-09-26T01:00:00Z",
        )
    with pytest.raises(InvestigationFixtureError, match="claims must be a sequence"):
        bundle.to_report(
            report_id="r-bad",
            investigation_id="inv-i2",
            request=_request(),
            claims="c-1",  # type: ignore[arg-type]
            generated_at="2026-09-26T01:00:00Z",
        )
    with pytest.raises(InvestigationFixtureError, match="claims entries"):
        bundle.to_report(
            report_id="r-bad",
            investigation_id="inv-i2",
            request=_request(),
            claims=("c-1",),  # type: ignore[arg-type]
            generated_at="2026-09-26T01:00:00Z",
        )
    with pytest.raises(InvestigationFixtureError, match="artifact_digests"):
        bundle.to_report(
            report_id="r-bad",
            investigation_id="inv-i2",
            request=_request(),
            artifact_digests=ARTIFACT_DIGEST,  # type: ignore[arg-type]
            generated_at="2026-09-26T01:00:00Z",
        )
    with pytest.raises(InvestigationFixtureError, match="evidences must be a sequence"):
        bundle.to_report(
            report_id="r-bad",
            investigation_id="inv-i2",
            request=_request(),
            evidences="ev-1",  # type: ignore[arg-type]
            generated_at="2026-09-26T01:00:00Z",
        )
    with pytest.raises(InvestigationFixtureError, match="evidences entries"):
        bundle.to_report(
            report_id="r-bad",
            investigation_id="inv-i2",
            request=_request(),
            evidences=(1,),  # type: ignore[arg-type]
            generated_at="2026-09-26T01:00:00Z",
        )


def test_defensive_type_and_size_edges(tmp_path: pathlib.Path) -> None:
    live = _golden().get("fix-live-original")
    with pytest.raises(InvestigationFixtureError, match="fixture_id"):
        replace(live, fixture_id="-bad-id")
    with pytest.raises(InvestigationFixtureError, match="exceeds 4096 bytes"):
        _make_fixture(content_type="x" * 4097)
    with pytest.raises(InvestigationFixtureError, match="content_file"):
        _make_fixture(content_file="")
    with pytest.raises(InvestigationFixtureError, match="SourceSnapshot or None"):
        replace(live, snapshot="snap-live-original")  # type: ignore[arg-type]
    with pytest.raises(InvestigationFixtureError, match="payload must be bytes"):
        replace(live, payload=bytearray(b"abc"))  # type: ignore[arg-type]
    with pytest.raises(InvestigationFixtureError, match="JSON object"):
        FixtureBundle.from_dict([])  # type: ignore[arg-type]
    with pytest.raises(InvestigationFixtureError, match="JSON object"):
        SourceFixture.from_dict("bad")  # type: ignore[arg-type]
    with pytest.raises(InvestigationFixtureError, match="exceeds 10000 items"):
        FixtureBundle.from_dict(
            {
                "schema": FIXTURE_BUNDLE_SCHEMA,
                "bundle_id": "b-many",
                "description": "d",
                "created_at": "2026-09-26T01:00:00Z",
                "fixtures": [{}] * 10_001,
            }
        )
    with pytest.raises(InvestigationFixtureError, match="list of objects"):
        FixtureBundle.from_dict(
            {
                "schema": FIXTURE_BUNDLE_SCHEMA,
                "bundle_id": "b-scalar",
                "description": "d",
                "created_at": "2026-09-26T01:00:00Z",
                "fixtures": [1],
            }
        )
    with pytest.raises(InvestigationFixtureError, match="must be a sequence"):
        FixtureBundle(
            bundle_id="b-str",
            description="d",
            created_at="2026-09-26T01:00:00Z",
            fixtures="fix-live-original",  # type: ignore[arg-type]
        )
    with pytest.raises(InvestigationFixtureError, match="SourceFixture instances"):
        FixtureBundle(
            bundle_id="b-bad-fx",
            description="d",
            created_at="2026-09-26T01:00:00Z",
            fixtures=("fix-live-original",),  # type: ignore[arg-type]
        )
    with pytest.raises(InvestigationFixtureError, match="SourceRelation instances"):
        FixtureBundle(
            bundle_id="b-bad-rel",
            description="d",
            created_at="2026-09-26T01:00:00Z",
            fixtures=(live,),
            relations=("rel-1",),  # type: ignore[arg-type]
        )
    assert set(_golden().snapshot_map) == {
        f.snapshot.snapshot_id for f in _golden().fixtures if f.snapshot is not None
    }

    oversized_bundle = tmp_path / "oversized_bundle.json"
    with oversized_bundle.open("wb") as fh:
        fh.truncate(4_194_305)
    with pytest.raises(InvestigationFixtureError, match="bundle exceeds size limit"):
        load_fixture_bundle(oversized_bundle)

    with pytest.raises(InvestigationFixtureError, match="requires a captured SourceSnapshot"):
        _make_fixture(snapshot=None)
    with pytest.raises(InvestigationFixtureError, match="snapshot.kind"):
        _make_fixture(
            evidence_level="E1",
            snapshot={**_fixture_dict()["snapshot"], "kind": "secondary"},
        )
    with pytest.raises(InvestigationFixtureError, match="non-empty excerpt"):
        _make_fixture(snapshot={**_fixture_dict()["snapshot"], "excerpt": ""})
    with pytest.raises(InvestigationFixtureError, match="missing field"):
        SourceFixture.from_dict({k: v for k, v in _fixture_dict().items() if k != "category"})
    with pytest.raises(InvestigationFixtureError, match="fixtures exceeds 10000"):
        FixtureBundle(
            bundle_id="b-big",
            description="d",
            created_at="2026-09-26T01:00:00Z",
            fixtures=(live,) * 10_001,
        )
    rel = _golden().relations[0]
    with pytest.raises(InvestigationFixtureError, match="duplicate relation_id"):
        replace(_golden(), relations=(rel, rel))
    deleted = _golden().get("fix-unresolved-deleted")
    assert replace(deleted, canonical_url=LIVE_URL).canonical_url == LIVE_URL
    with pytest.raises(InvestigationFixtureError, match="must not carry payload bytes"):
        replace(deleted, payload=b"tombstone")


def test_loader_wraps_os_errors(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_path = _copy_bundle_tree(tmp_path)
    original_read_bytes = pathlib.Path.read_bytes

    def _fail_bundle(self: pathlib.Path) -> bytes:
        if self.name == "source_fixtures_v1.json":
            raise PermissionError("denied")
        return original_read_bytes(self)

    monkeypatch.setattr(pathlib.Path, "read_bytes", _fail_bundle)
    with pytest.raises(InvestigationFixtureError, match="cannot read fixture bundle"):
        load_fixture_bundle(bundle_path)

    def _fail_payload(self: pathlib.Path) -> bytes:
        if self.name == "live_original.html":
            raise PermissionError("denied")
        return original_read_bytes(self)

    monkeypatch.setattr(pathlib.Path, "read_bytes", _fail_payload)
    with pytest.raises(InvestigationFixtureError, match="cannot read payload"):
        load_fixture_bundle(bundle_path)


# ---------------------------------------------------------------------------
# Review round 2 regressions (#1459): deterministic origin groups, mirror /
# primary-archive attribution, ASCII time, IPv6, surrogates, strict JSON,
# nested error wrapping, order-independent canonical bytes, E2 semantics
# ---------------------------------------------------------------------------


def _attempt_e2(
    bundle: FixtureBundle, left_sid: str, right_sid: str, *, report_id: str = "r-e2"
) -> InvestigationReport:
    ev = Evidence(
        evidence_id="ev-e2-attempt",
        claim_id="c-e2-attempt",
        level="E2",
        snapshot_ids=(left_sid, right_sid),
        independence="independent",
        note="attempted independent corroboration",
    )
    claim = Claim(
        claim_id="c-e2-attempt",
        investigation_id="inv-i2",
        text="Aurora Protocol v2.4 upgrade activates on 2026-10-15T00:00:00Z",
        status="corroborated",
        evidence_ids=("ev-e2-attempt",),
    )
    return bundle.to_report(
        report_id=report_id,
        investigation_id="inv-i2",
        request=_request(),
        claims=(claim,),
        evidences=(ev,),
        generated_at="2026-09-26T01:00:00Z",
    )


def _replace_fixture(
    bundle: FixtureBundle, fixture_id: str, new_fixture: SourceFixture
) -> FixtureBundle:
    return replace(
        bundle,
        fixtures=tuple(
            new_fixture if f.fixture_id == fixture_id else f for f in bundle.fixtures
        ),
    )


def test_golden_index_search_cannot_e2_corroborate_live_original() -> None:
    bundle = _golden()
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(bundle, "snap-live-original", "snap-index-search")


@pytest.mark.parametrize(
    "fixture_id",
    ["fix-official-mirror", "fix-archive-snapshot", "fix-index-rss", "fix-index-search"],
)
def test_empty_relations_auto_supplement_same_origin_and_block_e2(
    fixture_id: str,
) -> None:
    bundle = _golden()
    stripped = replace(bundle, relations=())
    derived_sid = stripped.get(fixture_id).snapshot.snapshot_id

    auto_relations = [
        r
        for r in stripped.effective_relations()
        if r.from_snapshot == derived_sid and r.to_snapshot == "snap-live-original"
    ]
    assert len(auto_relations) == 1
    assert auto_relations[0].relation in {"same_source_group", "derives_from"}
    assert auto_relations[0].independence == "same_entity"
    assert auto_relations[0].relation_id.startswith("auto-origin-")

    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(stripped, "snap-live-original", derived_sid)

    # Reversed input order yields the exact same auto-derived relation id.
    reversed_stripped = replace(stripped, fixtures=tuple(reversed(stripped.fixtures)))
    assert reversed_stripped.effective_relations() == stripped.effective_relations()

    # A legitimate E3 report on the stripped bundle carries the auto-derived edge.
    e3 = stripped.get("fix-live-original").to_evidence(evidence_id="ev-ok", claim_id="c-ok")
    report = stripped.to_report(
        report_id="r-auto",
        investigation_id="inv-i2",
        request=_request(),
        claims=(
            Claim(
                claim_id="c-ok",
                investigation_id="inv-i2",
                text="activation time",
                status="verified",
                evidence_ids=("ev-ok",),
            ),
        ),
        evidences=(e3,),
        generated_at="2026-09-26T01:00:00Z",
    )
    assert auto_relations[0].relation_id in {r.relation_id for r in report.relations}


def _auto_origin_map(bundle: FixtureBundle) -> dict[str, str]:
    return {
        r.from_snapshot: r.to_snapshot
        for r in bundle.effective_relations()
        if r.relation_id.startswith("auto-origin-")
    }


def test_transitive_canonical_resolution_and_shared_hash_link_to_live_original() -> None:
    bundle = _golden()
    # Chain: quotation -> mirror requested_url -> live original.
    chained = replace(
        bundle.get("fix-secondary-quote"),
        canonical_url=bundle.get("fix-official-mirror").requested_url,
    )
    stripped = replace(bundle, relations=())
    assert "snap-secondary-quote" not in _auto_origin_map(stripped)
    chained_bundle = _replace_fixture(stripped, "fix-secondary-quote", chained)
    assert _auto_origin_map(chained_bundle)["snap-secondary-quote"] == "snap-live-original"
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(chained_bundle, "snap-live-original", "snap-secondary-quote")

    # Verbatim syndicated copy with a different URL but identical content hash.
    syndicated = replace(
        bundle.get("fix-secondary-quote"),
        canonical_url="https://press.fixture.invalid/articles/aurora-upgrade-analysis",
        content_sha256=bundle.get("fix-live-original").content_sha256,
        snapshot=replace(
            bundle.get("fix-secondary-quote").snapshot,
            content_hash=bundle.get("fix-live-original").content_sha256,
        ),
        payload=bundle.get("fix-live-original").payload,
    )
    syn_bundle = _replace_fixture(stripped, "fix-secondary-quote", syndicated)
    assert _auto_origin_map(syn_bundle)["snap-secondary-quote"] == "snap-live-original"
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(syn_bundle, "snap-live-original", "snap-secondary-quote")


def test_mirror_and_primary_archive_require_matching_live_original_hash() -> None:
    bundle = _golden()

    # 1) Mirror with 1 extra byte outside the excerpt, with recomputed hash.
    mirror = bundle.get("fix-official-mirror")
    tampered_payload = mirror.payload + b"\n<!-- mirror banner -->\n"
    tampered_mirror = replace(
        mirror,
        content_sha256=sha256_digest(tampered_payload),
        snapshot=replace(mirror.snapshot, content_hash=sha256_digest(tampered_payload)),
        payload=tampered_payload,
    )
    with pytest.raises(InvestigationFixtureError, match="content_sha256 must equal"):
        _replace_fixture(bundle, "fix-official-mirror", tampered_mirror)

    # 2) Toolbar-injected primary archive must not claim primary/E3.
    archive = bundle.get("fix-archive-snapshot")
    toolbar_payload = archive.payload.replace(b"<body>", b"<body><div>archive toolbar</div>")
    toolbar_digest = sha256_digest(toolbar_payload)
    primary_toolbar = replace(
        archive,
        content_sha256=toolbar_digest,
        snapshot=replace(archive.snapshot, content_hash=toolbar_digest),
        payload=toolbar_payload,
    )
    with pytest.raises(InvestigationFixtureError, match="modified archives must use"):
        _replace_fixture(bundle, "fix-archive-snapshot", primary_toolbar)

    # Downgrading the modified archive to secondary/E1 is accepted, produces E1
    # (never E3 verified), and still cannot E2-corroborate the canonical original.
    secondary_toolbar = replace(
        primary_toolbar,
        evidence_level="E1",
        snapshot=replace(primary_toolbar.snapshot, kind="secondary"),
    )
    downgraded_bundle = _replace_fixture(bundle, "fix-archive-snapshot", secondary_toolbar)
    ev = downgraded_bundle.get("fix-archive-snapshot").to_evidence(
        evidence_id="ev-arch", claim_id="c-arch"
    )
    assert ev.level == "E1"
    with pytest.raises(InvestigationFixtureError, match="supports standalone E1"):
        replace(secondary_toolbar, evidence_level="E3")
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(downgraded_bundle, "snap-live-original", "snap-archive-snapshot")

    # 3) Fabricated canonical_url pointing to a non-existent original.
    fabricated = replace(mirror, canonical_url="https://nonexistent.fixture.invalid/origin")
    with pytest.raises(InvestigationFixtureError, match="canonical_url must match"):
        _replace_fixture(bundle, "fix-official-mirror", fabricated)
    with pytest.raises(InvestigationFixtureError, match="canonical_url must match"):
        FixtureBundle(
            bundle_id="b-fabricated-archive",
            description="d",
            created_at="2026-09-26T01:00:00Z",
            fixtures=(
                bundle.get("fix-live-original"),
                replace(archive, canonical_url="https://nonexistent.fixture.invalid/origin"),
            ),
        )

    # 4) Standalone mirror bundle without any live_original is rejected.
    with pytest.raises(InvestigationFixtureError, match="canonical_url must match"):
        FixtureBundle(
            bundle_id="b-mirror-only",
            description="d",
            created_at="2026-09-26T01:00:00Z",
            fixtures=(mirror,),
        )


def test_same_origin_independent_corroborates_relation_rejected() -> None:
    bundle = _golden()
    bad_rel = SourceRelation(
        relation_id="rel-fake-mirror-corrob",
        from_snapshot="snap-live-original",
        to_snapshot="snap-official-mirror",
        relation="corroborates",
        independence="independent",
    )
    with pytest.raises(InvestigationFixtureError, match="same-origin snapshots"):
        replace(bundle, relations=bundle.relations + (bad_rel,))

    # Same via explicit derives_from between two otherwise independent outlets.
    derive_rel = SourceRelation(
        relation_id="rel-quote-derives-collective",
        from_snapshot="snap-secondary-quote",
        to_snapshot="snap-secondary-corroboration",
        relation="derives_from",
        independence="unknown",
    )
    fake_corrob = SourceRelation(
        relation_id="rel-fake-outlet-corrob",
        from_snapshot="snap-secondary-quote",
        to_snapshot="snap-secondary-corroboration",
        relation="corroborates",
        independence="independent",
    )
    with pytest.raises(InvestigationFixtureError, match="same-origin snapshots"):
        replace(bundle, relations=bundle.relations + (derive_rel, fake_corrob))


def test_auto_derived_relation_id_collision_rejected() -> None:
    bundle = replace(_golden(), relations=())
    digest = hashlib.sha256(b"snap-index-rss\0snap-live-original").hexdigest()
    collision = SourceRelation(
        relation_id=f"auto-origin-{digest}",
        from_snapshot="snap-secondary-quote",
        to_snapshot="snap-secondary-corroboration",
        relation="corroborates",
        independence="independent",
    )
    colliding = replace(bundle, relations=(collision,))
    with pytest.raises(InvestigationFixtureError, match="relation_id collision"):
        colliding.effective_relations()
    with pytest.raises(InvestigationFixtureError, match="relation_id collision"):
        colliding.to_report(
            report_id="r-collision",
            investigation_id="inv-i2",
            request=_request(),
            generated_at="2026-09-26T01:00:00Z",
        )


@pytest.mark.parametrize(
    "field",
    ["description", "content_type", "requested_url", "content_file", "canonical_url"],
)
def test_lone_surrogates_rejected_as_fixture_errors(field: str) -> None:
    bundle = _golden()
    if field == "description":
        with pytest.raises(InvestigationFixtureError, match="surrogates"):
            replace(bundle, description="bad \ud800")
        return
    with pytest.raises(InvestigationFixtureError, match="surrogates"):
        _make_fixture(**{field: "bad-\udfff"})


def test_escaped_surrogates_in_json_and_snapshot_rejected() -> None:
    raw = json.loads(GOLDEN_BUNDLE.read_text(encoding="utf-8"))
    bad_desc = {**raw, "description": "lone \ud800 surrogate"}
    with pytest.raises(InvestigationFixtureError, match="surrogates") as exc_info:
        FixtureBundle.from_dict(bad_desc)
    assert isinstance(exc_info.value.__cause__, UnicodeEncodeError)

    bad_snap = _fixture_dict()
    bad_snap["snapshot"] = {**bad_snap["snapshot"], "excerpt": "bad \ud800 excerpt"}
    with pytest.raises(InvestigationFixtureError, match="invalid nested snapshot") as exc_info:
        SourceFixture.from_dict(bad_snap)
    assert isinstance(exc_info.value.__cause__, UnicodeEncodeError)

    # Escaped surrogate inside raw JSON bytes must also fail cleanly.
    raw_bytes = GOLDEN_BUNDLE.read_bytes().replace(
        b'"description":"Deterministic', b'"description":"\\ud800 Deterministic', 1
    )
    with pytest.raises(InvestigationFixtureError, match="surrogates"):
        FixtureBundle.from_canonical_bytes(raw_bytes)


def test_json_duplicate_keys_non_finite_and_invalid_utf8_rejected() -> None:
    text = GOLDEN_BUNDLE.read_text(encoding="utf-8").strip()
    # Top-level duplicate key
    dup_top = text.replace(
        '"bundle_id":"bundle-investigation-i2-v1",',
        '"bundle_id":"bundle-investigation-i2-v1","bundle_id":"bundle-investigation-i2-v1",',
        1,
    )
    with pytest.raises(InvestigationFixtureError, match="duplicate JSON key: 'bundle_id'"):
        FixtureBundle.from_canonical_bytes(dup_top.encode("utf-8"))

    # Nested duplicate key inside a snapshot object
    dup_nested = text.replace(
        '"snapshot_id":"snap-live-original"',
        '"snapshot_id":"snap-live-original","snapshot_id":"snap-live-original"',
        1,
    )
    with pytest.raises(InvestigationFixtureError, match="duplicate JSON key: 'snapshot_id'"):
        FixtureBundle.from_canonical_bytes(dup_nested.encode("utf-8"))

    for constant in ("NaN", "Infinity", "-Infinity"):
        bad_num = text.replace('"http_status":200', f'"http_status":{constant}', 1)
        with pytest.raises(InvestigationFixtureError, match="non-finite JSON number"):
            FixtureBundle.from_canonical_bytes(bad_num.encode("utf-8"))

    with pytest.raises(InvestigationFixtureError, match="not valid UTF-8"):
        FixtureBundle.from_canonical_bytes(b'{"description":"\xff\xfe"}')


def test_nested_contract_errors_wrapped_with_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # SourceFixture.from_dict wraps SourceSnapshot contract errors.
    bad_snap = _fixture_dict()
    bad_snap["snapshot"] = {**bad_snap["snapshot"], "kind": "not-a-kind"}
    with pytest.raises(InvestigationFixtureError, match="invalid nested snapshot") as exc_info:
        SourceFixture.from_dict(bad_snap)
    assert isinstance(exc_info.value.__cause__, InvestigationContractError)

    # FixtureBundle.from_dict wraps SourceRelation contract errors.
    raw = json.loads(GOLDEN_BUNDLE.read_text(encoding="utf-8"))
    raw["relations"] = [{**raw["relations"][0], "relation": "not-a-relation"}]
    with pytest.raises(InvestigationFixtureError, match="invalid nested relation") as exc_info:
        FixtureBundle.from_dict(raw)
    assert isinstance(exc_info.value.__cause__, InvestigationContractError)

    # to_evidence wraps Evidence construction errors.
    live = _golden().get("fix-live-original")
    with pytest.raises(InvestigationFixtureError, match="cannot build valid evidence") as exc_info:
        live.to_evidence(evidence_id="-bad-id", claim_id="c-1")
    assert isinstance(exc_info.value.__cause__, InvestigationContractError)

    unresolved = _golden().get("fix-unresolved-deleted")
    with pytest.raises(InvestigationFixtureError, match="cannot build valid evidence"):
        unresolved.to_evidence(evidence_id="-bad-id", claim_id="c-1")

    # to_report wraps InvestigationReport gate errors.
    bundle = _golden()
    with pytest.raises(
        InvestigationFixtureError, match="cannot assemble a valid report"
    ) as exc_info:
        bundle.to_report(
            report_id="-bad-report",
            investigation_id="inv-i2",
            request=_request(),
            generated_at="2026-09-26T01:00:00Z",
        )
    assert isinstance(exc_info.value.__cause__, InvestigationContractError)

    # to_canonical_bytes wraps canonical encoder failures.
    def _boom(value: Any) -> bytes:
        raise InvestigationContractError("encoder boom")

    monkeypatch.setattr(fixtures_mod, "canonical_json_bytes", _boom)
    with pytest.raises(InvestigationFixtureError, match="not canonically serializable") as exc_info:
        bundle.to_canonical_bytes()
    assert isinstance(exc_info.value.__cause__, InvestigationContractError)


def test_loader_checks_manifest_size_before_and_after_read(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    oversized = tmp_path / "huge.json"
    with oversized.open("wb") as fh:
        fh.truncate(4_194_305)

    original_read_bytes = pathlib.Path.read_bytes

    def _forbid_manifest_read(self: pathlib.Path) -> bytes:
        if self == oversized:
            raise AssertionError("oversized manifest must be rejected before read_bytes")
        return original_read_bytes(self)

    monkeypatch.setattr(pathlib.Path, "read_bytes", _forbid_manifest_read)
    with pytest.raises(InvestigationFixtureError, match="bundle exceeds size limit"):
        load_fixture_bundle(oversized)

    # Post-read recheck covers a file that grows (or lies about size) after stat.
    small = tmp_path / "small.json"
    small.write_bytes(b"{}")
    monkeypatch.setattr(
        pathlib.Path, "read_bytes", lambda self: b" " * (4_194_305)
    )
    with pytest.raises(InvestigationFixtureError, match="bundle exceeds size limit"):
        load_fixture_bundle(small)


# ---------------------------------------------------------------------------
# Review round 3 regressions (#1459): full star projection over bucket-union
# components, unresolved_source canonical anchors, linear scaling, huge ints
# ---------------------------------------------------------------------------


def _synthetic_captured(
    fixture_id: str,
    *,
    requested_url: str,
    category: str = "secondary_quotation",
    canonical_url: str = "",
    payload: bytes | None = None,
    kind: str | None = None,
    source_id: str | None = None,
    archived_at: str = "",
) -> SourceFixture:
    body = (
        payload
        if payload is not None
        else f"<html><body>{fixture_id} unique capture body</body></html>".encode("utf-8")
    )
    digest = sha256_digest(body)
    defaults = {
        "live_original": ("live_http", "available", "primary", "E3"),
        "official_mirror": ("official_mirror", "available", "primary", "E3"),
        "index_metadata": ("search_index", "metadata_only", "tertiary", "E1"),
        "archive_snapshot": ("web_archive", "available", "primary", "E3"),
        "secondary_quotation": ("secondary_quote", "available", "secondary", "E1"),
    }
    method, availability, default_kind, level = defaults[category]
    snap_kind = kind or default_kind
    if snap_kind != "primary":
        level = "E1"
    snapshot = SourceSnapshot(
        snapshot_id="snap-" + fixture_id.removeprefix("fix-"),
        source_id=source_id or f"src-{fixture_id}",
        uri=requested_url,
        captured_at="2026-09-26T00:50:00Z",
        content_hash=digest,
        kind=snap_kind,
        excerpt=body.decode("utf-8") if payload is not None else fixture_id,
    )
    return SourceFixture(
        fixture_id=fixture_id,
        category=category,
        retrieval_method=method,
        availability=availability,
        evidence_level=level,
        requested_url=requested_url,
        retrieved_at="2026-09-26T00:50:00Z",
        canonical_url=canonical_url,
        http_status=200,
        content_type="text/html; charset=utf-8",
        content_file=f"sources/{fixture_id}.html",
        content_sha256=digest,
        archived_at=archived_at,
        snapshot=snapshot,
    ).with_payload(body)


def test_same_url_two_live_captures_cannot_e2_corroborate() -> None:
    bundle = _golden()
    live2 = _synthetic_captured(
        "fix-live-2", category="live_original", requested_url=LIVE_URL
    )
    two_live = replace(bundle, fixtures=bundle.fixtures + (live2,), relations=())
    # "fix-live-2" < "fix-live-original", so fix-live-2 is the live anchor.
    assert ("snap-live-original", "snap-live-2") in two_live._origin_star_edges()
    auto = {
        (r.from_snapshot, r.to_snapshot): (r.relation, r.independence)
        for r in two_live.effective_relations()
        if r.relation_id.startswith("auto-origin-")
    }
    assert auto[("snap-live-original", "snap-live-2")] == (
        "same_source_group",
        "same_entity",
    )
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(two_live, "snap-live-original", "snap-live-2")

    # Distinct live URLs sharing identical payload bytes also share one origin.
    live1 = bundle.get("fix-live-original")
    live3 = _synthetic_captured(
        "fix-live-3",
        category="live_original",
        requested_url="https://aurora.fixture.invalid/announcements/copy",
        payload=live1.payload,
    )
    same_hash_live = replace(bundle, fixtures=bundle.fixtures + (live3,), relations=())
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(same_hash_live, "snap-live-original", "snap-live-3")


def test_cyclic_and_multihop_live_canonical_urls_form_one_star() -> None:
    url_a, url_b, url_c = (
        "https://a.fixture.invalid/n",
        "https://b.fixture.invalid/n",
        "https://c.fixture.invalid/n",
    )
    live_a = _synthetic_captured(
        "fix-live-a", category="live_original", requested_url=url_a, canonical_url=url_b
    )
    live_b = _synthetic_captured(
        "fix-live-b", category="live_original", requested_url=url_b, canonical_url=url_c
    )
    live_c = _synthetic_captured(
        "fix-live-c", category="live_original", requested_url=url_c, canonical_url=url_a
    )
    cyclic = FixtureBundle(
        bundle_id="b-cyclic-live",
        description="cyclic canonical live originals",
        created_at="2026-09-26T01:00:00Z",
        fixtures=(live_c, live_a, live_b),
        relations=(),
    )
    expected = (("snap-live-b", "snap-live-a"), ("snap-live-c", "snap-live-a"))
    assert cyclic._origin_star_edges() == expected
    reversed_cyclic = replace(cyclic, fixtures=(live_b, live_c, live_a))
    assert reversed_cyclic._origin_star_edges() == expected
    for left, right in (
        ("snap-live-a", "snap-live-b"),
        ("snap-live-a", "snap-live-c"),
        ("snap-live-b", "snap-live-c"),
    ):
        with pytest.raises(InvestigationFixtureError, match="same source group"):
            _attempt_e2(cyclic, left, right)


def test_multihop_mirror_and_index_chain_blocks_e2() -> None:
    bundle = _golden()
    hop1 = _synthetic_captured(
        "fix-hop-1", requested_url="https://press.fixture.invalid/1", canonical_url=LIVE_URL
    )
    hop2 = _synthetic_captured(
        "fix-hop-2",
        requested_url="https://press.fixture.invalid/2",
        canonical_url="https://press.fixture.invalid/1",
    )
    hop3 = _synthetic_captured(
        "fix-hop-3",
        category="index_metadata",
        requested_url="https://search.fixture.invalid/3",
        canonical_url="https://press.fixture.invalid/2",
    )
    chained = replace(bundle, fixtures=bundle.fixtures + (hop1, hop2, hop3), relations=())
    stars = dict(chained._origin_star_edges())
    for sid in ("snap-hop-1", "snap-hop-2", "snap-hop-3"):
        assert stars[sid] == "snap-live-original"
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(chained, "snap-live-original", "snap-hop-3")
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(chained, "snap-hop-1", "snap-hop-3")


def test_shared_hash_bridge_blocks_e2_between_distinct_live_urls() -> None:
    live_a = _synthetic_captured(
        "fix-live-a", category="live_original", requested_url="https://a.fixture.invalid/n"
    )
    live_b = _synthetic_captured(
        "fix-live-b", category="live_original", requested_url="https://b.fixture.invalid/n"
    )
    wire_url = "https://wire.fixture.invalid/shared"
    bridge1 = _synthetic_captured(
        "fix-bridge-1", requested_url=wire_url, payload=live_a.payload
    )
    bridge2 = _synthetic_captured(
        "fix-bridge-2", requested_url=wire_url, payload=live_b.payload
    )
    bridged = FixtureBundle(
        bundle_id="b-hash-bridge",
        description="shared hash and url bridge across live urls",
        created_at="2026-09-26T01:00:00Z",
        fixtures=(live_b, bridge2, live_a, bridge1),
        relations=(),
    )
    assert set(bridged._origin_star_edges()) == {
        ("snap-bridge-1", "snap-live-a"),
        ("snap-bridge-2", "snap-live-a"),
        ("snap-live-b", "snap-live-a"),
    }
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(bridged, "snap-live-a", "snap-live-b")

    fake = SourceRelation(
        relation_id="rel-fake-bridged-live",
        from_snapshot="snap-live-a",
        to_snapshot="snap-live-b",
        relation="corroborates",
        independence="independent",
    )
    with pytest.raises(InvestigationFixtureError, match="same-origin snapshots"):
        replace(bridged, relations=(fake,))


def test_live_less_verbatim_reposts_share_group_and_anchor() -> None:
    rep_a = _synthetic_captured(
        "fix-rep-a", requested_url="https://a.fixture.invalid/copy"
    )
    rep_b = _synthetic_captured(
        "fix-rep-b", requested_url="https://b.fixture.invalid/copy", payload=rep_a.payload
    )
    no_live = FixtureBundle(
        bundle_id="b-live-less-reposts",
        description="byte-identical reposts without live original",
        created_at="2026-09-26T01:00:00Z",
        fixtures=(rep_b, rep_a),
        relations=(),
    )
    assert no_live._origin_star_edges() == (("snap-rep-b", "snap-rep-a"),)
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(no_live, "snap-rep-a", "snap-rep-b")

    # Live-less shared canonical target with different payload hashes.
    origin = "https://origin.fixture.invalid/story"
    syn_a = _synthetic_captured(
        "fix-syn-a", requested_url="https://a.fixture.invalid/s", canonical_url=origin
    )
    syn_b = _synthetic_captured(
        "fix-syn-b", requested_url="https://b.fixture.invalid/s", canonical_url=origin
    )
    syndicated = FixtureBundle(
        bundle_id="b-live-less-syndicated",
        description="shared canonical without live original",
        created_at="2026-09-26T01:00:00Z",
        fixtures=(syn_b, syn_a),
        relations=(),
    )
    assert syndicated._origin_star_edges() == (("snap-syn-b", "snap-syn-a"),)
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(syndicated, "snap-syn-a", "snap-syn-b")


def test_unresolved_source_anchors_mirror_and_primary_archive_e3() -> None:
    bundle = _golden()
    deleted = bundle.get("fix-unresolved-deleted")
    mirror = _synthetic_captured(
        "fix-mirror-recovered",
        category="official_mirror",
        requested_url="https://mirror.aurora-fixture.invalid/legacy",
        canonical_url=deleted.requested_url,
    )
    archive = _synthetic_captured(
        "fix-archive-recovered",
        category="archive_snapshot",
        requested_url=(
            "https://web.archive.fixture.invalid/web/20260801/"
            "https://aurora.fixture.invalid/announcements/2026-08-01-legacy-notice"
        ),
        canonical_url=deleted.requested_url,
        archived_at="2026-08-01T10:00:00Z",
    )
    recovered = FixtureBundle(
        bundle_id="b-recovered-from-deleted",
        description="E3 recovery from official mirror and primary archive after 410",
        created_at="2026-09-26T01:00:00Z",
        fixtures=(deleted, mirror, archive),
        relations=(),
    )
    # Both copies declare the same deleted canonical URL, so they share one
    # origin group (anchored at fix-archive-recovered) and cannot E2 each other.
    auto = [
        (r.from_snapshot, r.to_snapshot, r.relation, r.independence)
        for r in recovered.effective_relations()
    ]
    assert auto == [
        ("snap-mirror-recovered", "snap-archive-recovered", "same_source_group", "same_entity")
    ]
    with pytest.raises(InvestigationFixtureError, match="same source group"):
        _attempt_e2(recovered, "snap-mirror-recovered", "snap-archive-recovered")

    for fixture in (mirror, archive):
        ev = fixture.to_evidence(evidence_id=f"ev-{fixture.fixture_id}", claim_id="c-rec")
        assert ev.level == "E3"
        report = recovered.to_report(
            report_id=f"report-{fixture.fixture_id}",
            investigation_id="inv-i2",
            request=_request(),
            claims=(
                Claim(
                    claim_id="c-rec",
                    investigation_id="inv-i2",
                    text="legacy notice recovered from authoritative copy",
                    status="verified",
                    evidence_ids=(ev.evidence_id,),
                ),
            ),
            evidences=(ev,),
            generated_at="2026-09-26T01:00:00Z",
        )
        assert report.claims[0].status == "verified"
        assert len(report.relations) == 1

    # If a live_original also exists at the same URL, hash equality still applies.
    live_same_url = _synthetic_captured(
        "fix-live-same-url", category="live_original", requested_url=deleted.requested_url
    )
    with pytest.raises(InvestigationFixtureError, match="content_sha256 must equal"):
        replace(recovered, fixtures=recovered.fixtures + (live_same_url,))
    matching_mirror = replace(
        mirror,
        content_sha256=live_same_url.content_sha256,
        snapshot=replace(
            live_same_url.snapshot,
            snapshot_id="snap-mirror-recovered",
            uri=mirror.requested_url,
            captured_at=mirror.retrieved_at,
        ),
        payload=live_same_url.payload,
    )
    ok_bundle = replace(recovered, fixtures=(deleted, live_same_url, matching_mirror))
    assert ok_bundle.get("fix-mirror-recovered").evidence_level == "E3"


def test_origin_star_construction_is_linear_for_2000_same_url_fixtures() -> None:
    n = 2_000
    fixtures = tuple(
        _synthetic_captured(
            f"fix-bulk-{i:04d}",
            category="live_original" if i % 2 == 0 else "secondary_quotation",
            requested_url=LIVE_URL,
        )
        for i in range(n)
    )
    start = time.perf_counter()
    bulk = FixtureBundle(
        bundle_id="b-bulk-2000",
        description="2000 same-url fixtures",
        created_at="2026-09-26T01:00:00Z",
        fixtures=fixtures,
        relations=(),
    )
    stars = bulk._origin_star_edges()
    relations = bulk.effective_relations()
    elapsed = time.perf_counter() - start
    print(f"\nN={n} same-URL bundle + star + effective_relations: {elapsed * 1000:.2f} ms")
    assert len(stars) == n - 1
    assert len(relations) == n - 1
    assert elapsed < 0.2, f"origin grouping took {elapsed:.3f}s (expected < 0.2s)"


def test_huge_json_integer_wrapped_as_fixture_error() -> None:
    payload = (
        b'{"schema":"trustforge.investigation.fixtures/v1","bundle_id":'
        + b"9" * 5000
        + b"}"
    )
    with pytest.raises(InvestigationFixtureError, match="out of range") as exc_info:
        FixtureBundle.from_canonical_bytes(payload)
    assert isinstance(exc_info.value.__cause__, ValueError)
