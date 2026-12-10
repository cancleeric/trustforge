"""Investigation Mode I4: source relation classification and independence groups (#1461).

Platform-owned, deterministic classification/inference layer on top of the I1
investigation contract (:mod:`trustforge.investigation_contract`) and the I2
source/archive fixtures (:mod:`trustforge.investigation_fixtures`).  No ML
clustering, no network, no clocks, and no file IO live in this module.

Relation kinds (:data:`RELATION_KINDS`)
---------------------------------------
``original``
    Canonical origin of an origin group, or an affirmatively independent report
    (``corroborates`` + ``independence="independent"`` with no lineage edge).
``official_mirror``
    Publisher-operated mirror of the target's canonical URL / primary bytes.
``syndicated_copy``
    Verbatim republication, wire repost, third-party archival capture, or
    same-canonical-document metadata pointer.  Never independent corroboration.
``quote``
    Secondary text whose captured excerpt quotes the target verbatim (or an
    explicit ``derives_from`` quotation edge) without an affirmative independent
    corroboration declaration.  Never independent corroboration of its source.
``update``
    Later edition of the same canonical article by the same source (same
    canonical URL key + ``source_id``, different content hash, later capture),
    or an explicit ``update`` declaration.  Same lineage, not an independent vote.
``contradiction``
    Explicit ``contradicts`` relation or ``contradiction`` declaration.  Distinct
    origin group that conflicts with the corroborating set.
``unknown``
    Insufficient evidence.  Independence stays ``unknown`` — never guessed as
    ``independent`` and never counted in ``independent_group_count``.

Canonical URL normalization rules (:func:`canonicalize_url`)
------------------------------------------------------------
1. Only absolute ``http``/``https`` URLs are groupable; credentials, backslashes,
   whitespace/control characters, malformed hosts, and out-of-range ports are
   rejected (``try_canonicalize_url`` returns ``None`` instead of raising).
2. Scheme and host are lowercased; a single trailing DNS root dot on the host is
   removed; IPv6 hex digits inside ``[...]`` are lowercased.  ``www.`` is *not*
   stripped and path case is preserved.
3. Default ports (``http:80``, ``https:443``) are removed; non-default ports are
   kept.  ``http`` and ``https`` remain distinct schemes.
4. Fragments (``#...``, including text fragments) are always stripped because
   they are client-side only.  An empty path becomes ``/``.
5. Tracking query parameters are stripped case-insensitively (after
   form/percent-decoding the parameter name): prefixes ``utm_``, ``mc_``,
   ``pk_``, ``piwik_``, ``matomo_`` and exact names in
   :data:`TRACKING_QUERY_PARAMS`.
6. Remaining query semantics are preserved: values and bare-key vs ``key=``
   forms are kept verbatim, empty ``&`` segments are dropped, and parameters
   are stably sorted by decoded name (preserving the relative order of repeated
   keys).  If no parameters remain, ``?`` is omitted.

Independence and dedup invariants
---------------------------------
- Origin groups merge snapshots sharing ``source_id``, normalized requested or
  canonical URL keys, ``content_hash``, I1 ``same_source_group``/``derives_from``
  /``same_entity`` edges, I4 same-origin declarations, or (bounded) verbatim
  primary-payload quotation without an independent-corroboration override.
- ``independent_group_count`` counts only the anchor origin group plus origin
  groups reachable through affirmative ``independent`` corroboration edges that
  do not contradict any group already in the corroborating set.  Groups with no
  confirmed independence stay ``unknown`` and are never counted as independent.
- Every multi-member origin group projects a ``same_source_group``
  (``same_entity``) star to its anchor in :attr:`RelationAnalysis.relations`, so
  I1 ``InvestigationReport`` rejects E2 corroboration across mirrors/reposts
  even when URLs differed only by tracking parameters or fragments.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, ClassVar, Iterable, Mapping

from trustforge.investigation_contract import (
    SOURCE_INDEPENDENCE,
    SOURCE_RELATIONS,
    InvestigationContractError,
    InvestigationReport,
    SourceRelation,
    SourceSnapshot,
    canonical_json_bytes,
)
from trustforge.investigation_fixtures import (
    FixtureBundle,
    SourceFixture,
    sha256_digest,
)

RELATION_SCHEMA = "trustforge.investigation.relations/v1"

RELATION_KINDS: tuple[str, ...] = (
    "original",
    "official_mirror",
    "syndicated_copy",
    "quote",
    "update",
    "contradiction",
    "unknown",
)

# Kinds that place ``from_snapshot`` in the same origin/lineage group as ``to_snapshot``.
SAME_ORIGIN_KINDS: frozenset[str] = frozenset(
    {"official_mirror", "syndicated_copy", "quote", "update"}
)

GROUP_ROLES: tuple[str, ...] = ("corroborating", "contradicting", "unknown")

TRACKING_QUERY_PREFIXES: tuple[str, ...] = (
    "utm_",
    "mc_",
    "pk_",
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
        "ref",
        "ref_src",
        "ref_url",
    }
)

DEFAULT_PORTS: Mapping[str, int] = MappingProxyType({"http": 80, "https": 443})

# Short strings ("the", "a") occurring in a payload do not prove quotation.
MIN_QUOTE_EXCERPT_CHARS = 20

_MAX_URL_BYTES = 2048
_MAX_COLLECTION_ITEMS = 10_000
_MAX_QUOTE_SCAN_PAIRS = 50_000

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
_TOKEN = re.compile(r"[a-z][a-z0-9_]{0,63}\Z", re.ASCII)
_ISO_UTC = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z", re.ASCII
)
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


class InvestigationRelationError(InvestigationContractError):
    """A source relation input or classification violates the I4 boundary."""


# ---------------------------------------------------------------------------
# Pure validators
# ---------------------------------------------------------------------------


def _check_utf8(name: str, value: str, *, max_bytes: int) -> None:
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvestigationRelationError(
            f"{name} contains unpaired Unicode surrogates"
        ) from exc
    if len(encoded) > max_bytes:
        raise InvestigationRelationError(f"{name} exceeds {max_bytes} bytes")


def _check_id(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _ID.match(value):
        raise InvestigationRelationError(f"{name} must be a 1-128 char id, got {value!r}")
    return value


def _check_iso(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _ISO_UTC.match(value):
        raise InvestigationRelationError(
            f"{name} must be an ISO-8601 UTC string (YYYY-MM-DDTHH:MM:SSZ), got {value!r}"
        )
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise InvestigationRelationError(
            f"{name} must be a valid UTC calendar timestamp, got {value!r}"
        ) from exc
    return value


def _check_choice(name: str, value: Any, allowed: Iterable[str]) -> str:
    options = tuple(allowed)
    if not isinstance(value, str) or value not in options:
        raise InvestigationRelationError(f"{name} must be one of {options}, got {value!r}")
    return value


def _check_count(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvestigationRelationError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _strict_fields(cls_name: str, data: Mapping[str, Any], expected: frozenset[str]) -> None:
    if not isinstance(data, Mapping):
        raise InvestigationRelationError(f"{cls_name} payload must be a JSON object")
    unknown = set(data) - expected
    if unknown:
        raise InvestigationRelationError(f"{cls_name}: unknown fields {sorted(unknown)}")


def _require_object_list(cls_name: str, field_name: str, value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InvestigationRelationError(
            f"{cls_name} field {field_name!r} must be a list of objects"
        )
    if len(value) > _MAX_COLLECTION_ITEMS:
        raise InvestigationRelationError(f"{field_name} exceeds {_MAX_COLLECTION_ITEMS} items")
    for item in value:
        if not isinstance(item, Mapping):
            raise InvestigationRelationError(
                f"{cls_name} field {field_name!r} must be a list of objects"
            )
    return list(value)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InvestigationRelationError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> Any:
    raise InvestigationRelationError(f"non-finite JSON number is not allowed: {value}")


# ---------------------------------------------------------------------------
# Canonical URL normalization (self-contained; no urllib / network stack)
# ---------------------------------------------------------------------------


def _percent_decode_name(raw_name: str) -> str:
    """Decode form/percent-encoded query names without urllib; fail safe to raw."""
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
    lowered = _percent_decode_name(raw_name).lower()
    if lowered in TRACKING_QUERY_PARAMS:
        return True
    return any(lowered.startswith(prefix) for prefix in TRACKING_QUERY_PREFIXES)


def _canonicalize_query(query: str) -> str:
    kept: list[tuple[str, str, int, str]] = []
    for index, part in enumerate(query.split("&")):
        if not part:
            continue
        raw_name = part.partition("=")[0]
        if is_tracking_param(raw_name):
            continue
        kept.append((_percent_decode_name(raw_name), raw_name, index, part))
    # Stable by decoded/raw name + original index: distinct keys get a canonical
    # order while repeated keys keep their relative (potentially semantic) order.
    kept.sort(key=lambda item: (item[0], item[1], item[2]))
    return "&".join(item[3] for item in kept)


def canonicalize_url(url: str) -> str:
    """Return the deterministic canonical grouping key for an HTTP(S) URL.

    See the module docstring for the exact six normalization rules.  Raises
    :class:`InvestigationRelationError` when ``url`` is not a valid absolute
    HTTP(S) URL.
    """
    if not isinstance(url, str) or not url:
        raise InvestigationRelationError(f"url must be a 1-{_MAX_URL_BYTES} byte URL")
    _check_utf8("url", url, max_bytes=_MAX_URL_BYTES)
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
            ipaddress.IPv6Address(raw_host[1:-1])
        except ValueError as exc:
            raise InvestigationRelationError(f"url has an invalid IPv6 host: {url!r}") from exc
        host = "[" + raw_host[1:-1].lower() + "]"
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

    path = match.group("path") or "/"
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


# ---------------------------------------------------------------------------
# Input descriptor + pairwise classification
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceDescriptor:
    """One captured snapshot plus optional I2 provenance and explicit hints.

    ``declared_kind`` + ``declared_target`` let callers state relations that I1's
    four-value ``SOURCE_RELATIONS`` vocabulary cannot express directly (notably
    ``update`` and fine-grained ``official_mirror``/``syndicated_copy``/``quote``).
    ``payload``, when attached, must hash-match ``snapshot.content_hash`` and
    contain ``snapshot.excerpt`` verbatim (identical guarantee to I2).
    """

    snapshot: SourceSnapshot
    canonical_url: str = ""
    category: str = ""
    archived_at: str = ""
    payload: bytes = field(default=b"", repr=False)
    declared_kind: str = ""
    declared_target: str = ""
    declared_independence: str = "unknown"
    fixture_id: str = ""

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "snapshot",
            "canonical_url",
            "category",
            "archived_at",
            "declared_kind",
            "declared_target",
            "declared_independence",
            "fixture_id",
        }
    )

    def __post_init__(self) -> None:
        if not isinstance(self.snapshot, SourceSnapshot):
            raise InvestigationRelationError("snapshot must be a SourceSnapshot")
        if self.canonical_url:
            canonicalize_url(self.canonical_url)
        if self.category:
            _check_utf8("category", self.category, max_bytes=64)
            if not _TOKEN.match(self.category):
                raise InvestigationRelationError(
                    f"category must be a lowercase token, got {self.category!r}"
                )
        if self.archived_at:
            _check_iso("archived_at", self.archived_at)
        if self.declared_kind:
            _check_choice("declared_kind", self.declared_kind, RELATION_KINDS)
        _check_choice("declared_independence", self.declared_independence, SOURCE_INDEPENDENCE)
        if self.declared_target:
            _check_id("declared_target", self.declared_target)
            if self.declared_target == self.snapshot.snapshot_id:
                raise InvestigationRelationError("declared_target must not be a self-loop")
        if (
            self.declared_kind in SAME_ORIGIN_KINDS or self.declared_kind == "contradiction"
        ) and not self.declared_target:
            raise InvestigationRelationError(
                f"declared_kind {self.declared_kind!r} requires declared_target"
            )
        if self.declared_kind == "unknown" and self.declared_independence != "unknown":
            raise InvestigationRelationError(
                "declared_kind 'unknown' cannot declare a non-unknown independence"
            )
        if self.fixture_id:
            _check_id("fixture_id", self.fixture_id)
        if not isinstance(self.payload, bytes):
            raise InvestigationRelationError("payload must be bytes")
        if self.payload:
            self._verify_payload(self.payload)

    def _verify_payload(self, payload: bytes) -> None:
        if sha256_digest(payload) != self.snapshot.content_hash:
            raise InvestigationRelationError(
                f"payload sha256 mismatch for {self.snapshot.snapshot_id}"
            )
        excerpt = self.snapshot.excerpt
        if excerpt and excerpt.encode("utf-8") not in payload:
            raise InvestigationRelationError(
                f"snapshot excerpt for {self.snapshot.snapshot_id} "
                "does not occur verbatim in payload"
            )

    @property
    def snapshot_id(self) -> str:
        return self.snapshot.snapshot_id

    def url_keys(self) -> frozenset[str]:
        """Normalized grouping keys for ``snapshot.uri`` and ``canonical_url``."""
        keys = {
            key
            for key in (
                try_canonicalize_url(self.snapshot.uri),
                try_canonicalize_url(self.canonical_url),
            )
            if key is not None
        }
        return frozenset(keys)

    @classmethod
    def from_snapshot(cls, snapshot: SourceSnapshot) -> "SourceDescriptor":
        return cls(snapshot=snapshot)

    @classmethod
    def from_fixture(cls, fixture: SourceFixture) -> "SourceDescriptor":
        if not isinstance(fixture, SourceFixture):
            raise InvestigationRelationError("fixture must be a SourceFixture")
        if fixture.snapshot is None:
            raise InvestigationRelationError(
                f"unresolved fixture {fixture.fixture_id} has no captured snapshot"
            )
        return cls(
            snapshot=fixture.snapshot,
            canonical_url=fixture.canonical_url,
            category=fixture.category,
            archived_at=fixture.archived_at,
            payload=fixture.payload,
            fixture_id=fixture.fixture_id,
        )

    def with_declaration(
        self,
        *,
        kind: str,
        target: str = "",
        independence: str = "unknown",
    ) -> "SourceDescriptor":
        """Pure: return a copy carrying an explicit I4 relation declaration."""
        return replace(
            self,
            declared_kind=kind,
            declared_target=target,
            declared_independence=independence,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot": self.snapshot.to_dict(),
            "canonical_url": self.canonical_url,
            "category": self.category,
            "archived_at": self.archived_at,
            "declared_kind": self.declared_kind,
            "declared_target": self.declared_target,
            "declared_independence": self.declared_independence,
            "fixture_id": self.fixture_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SourceDescriptor":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        raw_snapshot = data.get("snapshot")
        if not isinstance(raw_snapshot, Mapping):
            raise InvestigationRelationError("snapshot must be a JSON object")
        try:
            snapshot = SourceSnapshot.from_dict(raw_snapshot)
        except InvestigationContractError as exc:
            raise InvestigationRelationError(f"invalid nested snapshot: {exc}") from exc
        try:
            return cls(
                snapshot=snapshot,
                canonical_url=data.get("canonical_url", ""),
                category=data.get("category", ""),
                archived_at=data.get("archived_at", ""),
                declared_kind=data.get("declared_kind", ""),
                declared_target=data.get("declared_target", ""),
                declared_independence=data.get("declared_independence", "unknown"),
                fixture_id=data.get("fixture_id", ""),
            )
        except KeyError as exc:
            raise InvestigationRelationError(f"SourceDescriptor missing field {exc}") from exc


def _coerce_descriptor(source: SourceDescriptor | SourceSnapshot) -> SourceDescriptor:
    if isinstance(source, SourceDescriptor):
        return source
    if isinstance(source, SourceSnapshot):
        return SourceDescriptor.from_snapshot(source)
    raise InvestigationRelationError(
        f"source must be a SourceDescriptor or SourceSnapshot, got {type(source).__name__}"
    )


def _is_verbatim_quote(src: SourceDescriptor, dst: SourceDescriptor) -> bool:
    """True when ``src`` quotes ``dst`` verbatim without being a full copy."""
    if src.snapshot.content_hash and src.snapshot.content_hash == dst.snapshot.content_hash:
        return False
    excerpt = src.snapshot.excerpt.strip()
    if len(excerpt) < MIN_QUOTE_EXCERPT_CHARS:
        return False
    needle = excerpt.encode("utf-8")
    if dst.payload and needle in dst.payload:
        return True
    dst_excerpt = dst.snapshot.excerpt
    return bool(
        len(dst_excerpt) > len(excerpt)
        and dst.snapshot.kind == "primary"
        and src.snapshot.kind != "primary"
        and excerpt in dst_excerpt
    )


def _validate_relations(
    relations: Iterable[SourceRelation], snapshot_map: Mapping[str, SourceSnapshot]
) -> tuple[SourceRelation, ...]:
    if isinstance(relations, (str, bytes)):
        raise InvestigationRelationError("relations must be a sequence of SourceRelation")
    materialized = tuple(relations)
    if len(materialized) > _MAX_COLLECTION_ITEMS:
        raise InvestigationRelationError(f"relations exceeds {_MAX_COLLECTION_ITEMS} items")
    seen: set[str] = set()
    for relation in materialized:
        if not isinstance(relation, SourceRelation):
            raise InvestigationRelationError("relations entries must be SourceRelation instances")
        if relation.relation_id in seen:
            raise InvestigationRelationError(f"duplicate relation_id {relation.relation_id!r}")
        seen.add(relation.relation_id)
        if relation.from_snapshot == relation.to_snapshot:
            raise InvestigationRelationError(
                f"relation {relation.relation_id} must not be a self-loop"
            )
        for endpoint in (relation.from_snapshot, relation.to_snapshot):
            if endpoint not in snapshot_map:
                raise InvestigationRelationError(
                    f"relation {relation.relation_id} references unknown snapshot {endpoint!r}"
                )
    return tuple(sorted(materialized, key=lambda r: r.relation_id))


@dataclass(frozen=True, slots=True)
class RelationClassification:
    """Deterministic classification of how ``from_snapshot`` relates to ``to_snapshot``."""

    from_snapshot: str
    to_snapshot: str
    kind: str
    independence: str
    i1_relation: str = ""
    basis: str = ""

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"from_snapshot", "to_snapshot", "kind", "independence", "i1_relation", "basis"}
    )

    def __post_init__(self) -> None:
        _check_id("from_snapshot", self.from_snapshot)
        _check_id("to_snapshot", self.to_snapshot)
        if self.from_snapshot == self.to_snapshot:
            raise InvestigationRelationError("classification must not be a self-loop")
        _check_choice("kind", self.kind, RELATION_KINDS)
        _check_choice("independence", self.independence, SOURCE_INDEPENDENCE)
        if self.i1_relation:
            _check_choice("i1_relation", self.i1_relation, SOURCE_RELATIONS)
        _check_utf8("basis", self.basis, max_bytes=256)
        if self.kind == "unknown":
            if self.independence != "unknown" or self.i1_relation:
                raise InvestigationRelationError(
                    "unknown relation kind must keep independence='unknown' and no i1_relation"
                )
        elif self.kind in SAME_ORIGIN_KINDS and self.independence != "same_entity":
            raise InvestigationRelationError(
                f"{self.kind} must have independence='same_entity'"
            )
        elif self.kind == "contradiction" and self.i1_relation != "contradicts":
            raise InvestigationRelationError("contradiction must map to i1_relation='contradicts'")
        elif self.kind == "original" and self.independence == "independent":
            if self.i1_relation != "corroborates":
                raise InvestigationRelationError(
                    "independent original must map to i1_relation='corroborates'"
                )

    def to_source_relation(self, relation_id: str | None = None) -> SourceRelation | None:
        """Project to an I1 ``SourceRelation``; ``None`` when kind is ``unknown``."""
        if self.kind == "unknown" or not self.i1_relation:
            return None
        rid = relation_id or _derived_relation_id(
            "rel-i4", self.from_snapshot, self.to_snapshot, self.kind
        )
        return SourceRelation(
            relation_id=rid,
            from_snapshot=self.from_snapshot,
            to_snapshot=self.to_snapshot,
            relation=self.i1_relation,
            independence=self.independence,
            note=f"I4 {self.kind} ({self.basis})",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_snapshot": self.from_snapshot,
            "to_snapshot": self.to_snapshot,
            "kind": self.kind,
            "independence": self.independence,
            "i1_relation": self.i1_relation,
            "basis": self.basis,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RelationClassification":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                from_snapshot=data["from_snapshot"],
                to_snapshot=data["to_snapshot"],
                kind=data["kind"],
                independence=data["independence"],
                i1_relation=data.get("i1_relation", ""),
                basis=data.get("basis", ""),
            )
        except KeyError as exc:
            raise InvestigationRelationError(
                f"RelationClassification missing field {exc}"
            ) from exc


def classify_relation(
    from_source: SourceDescriptor | SourceSnapshot,
    to_source: SourceDescriptor | SourceSnapshot,
    *,
    relations: Iterable[SourceRelation] = (),
) -> RelationClassification:
    """Classify the directed relation ``from_source -> to_source``.

    ``from_source`` is the candidate report/copy and ``to_source`` is the
    reference/origin article.  Explicit declarations and hard lineage signals
    take precedence over soft heuristics; affirmative ``corroborates``
    (``independence="independent"``) without a lineage edge classifies as an
    independent ``original``.  Anything else stays ``unknown``.
    """
    src = _coerce_descriptor(from_source)
    dst = _coerce_descriptor(to_source)
    if src.snapshot_id == dst.snapshot_id:
        raise InvestigationRelationError("cannot classify a snapshot against itself")
    rels = tuple(relations)
    forward = [
        r for r in rels if r.from_snapshot == src.snapshot_id and r.to_snapshot == dst.snapshot_id
    ]
    backward = [
        r for r in rels if r.from_snapshot == dst.snapshot_id and r.to_snapshot == src.snapshot_id
    ]

    declared_here = src.declared_target == dst.snapshot_id and bool(src.declared_kind)
    if (
        any(r.relation == "contradicts" for r in forward + backward)
        or (declared_here and src.declared_kind == "contradiction")
    ):
        return RelationClassification(
            src.snapshot_id, dst.snapshot_id, "contradiction", "independent",
            "contradicts", "explicit_contradiction",
        )

    if declared_here:
        kind = src.declared_kind
        if kind in SAME_ORIGIN_KINDS:
            i1_rel = "same_source_group" if kind == "official_mirror" else "derives_from"
            return RelationClassification(
                src.snapshot_id, dst.snapshot_id, kind, "same_entity", i1_rel, "declared"
            )
        if kind == "original":
            if src.declared_independence == "independent":
                return RelationClassification(
                    src.snapshot_id, dst.snapshot_id, "original", "independent",
                    "corroborates", "declared_independent",
                )
            if src.declared_independence == "same_entity":
                return RelationClassification(
                    src.snapshot_id, dst.snapshot_id, "original", "same_entity",
                    "same_source_group", "declared_same_entity",
                )
            return RelationClassification(
                src.snapshot_id, dst.snapshot_id, "unknown", "unknown", "",
                "declared_independence_unconfirmed",
            )
        if kind == "unknown":
            return RelationClassification(
                src.snapshot_id, dst.snapshot_id, "unknown", "unknown", "", "declared_unknown"
            )

    shared_urls = src.url_keys() & dst.url_keys()
    same_hash = bool(src.snapshot.content_hash) and (
        src.snapshot.content_hash == dst.snapshot.content_hash
    )
    same_source = bool(src.snapshot.source_id) and (
        src.snapshot.source_id == dst.snapshot.source_id
    )
    has_same_group_edge = any(
        r.relation in {"same_source_group", "derives_from"} or r.independence == "same_entity"
        for r in forward
    )
    has_independent_corrob = any(
        r.relation == "corroborates" and r.independence == "independent"
        for r in forward + backward
    )

    if src.category == "official_mirror" and (shared_urls or any(r.relation == "same_source_group" for r in forward)):
        return RelationClassification(
            src.snapshot_id, dst.snapshot_id, "official_mirror", "same_entity",
            "same_source_group", "official_mirror",
        )
    if dst.category == "official_mirror" and shared_urls:
        return RelationClassification(
            src.snapshot_id, dst.snapshot_id, "original", "same_entity",
            "same_source_group", "canonical_origin_of_mirror",
        )

    if shared_urls or same_hash or has_same_group_edge:
        if shared_urls and same_source and not same_hash and (
            src.snapshot.captured_at > dst.snapshot.captured_at
        ):
            return RelationClassification(
                src.snapshot_id, dst.snapshot_id, "update", "same_entity",
                "derives_from", "newer_capture_same_canonical_url",
            )
        if _is_verbatim_quote(src, dst) and not same_hash:
            return RelationClassification(
                src.snapshot_id, dst.snapshot_id, "quote", "same_entity",
                "derives_from", "verbatim_excerpt_of_target",
            )
        if same_hash and not (shared_urls and same_source):
            basis = (
                "archive_verbatim_copy"
                if "archive_snapshot" in {src.category, dst.category}
                else "content_sha256_match"
            )
            i1_rel = (
                "same_source_group"
                if any(r.relation == "same_source_group" for r in forward)
                else "derives_from"
            )
            return RelationClassification(
                src.snapshot_id, dst.snapshot_id, "syndicated_copy", "same_entity", i1_rel, basis
            )
        if shared_urls and not same_hash:
            basis = (
                "shared_canonical_url_metadata"
                if "index_metadata" in {src.category, dst.category}
                else "shared_canonical_url"
            )
            return RelationClassification(
                src.snapshot_id, dst.snapshot_id, "syndicated_copy", "same_entity",
                "derives_from", basis,
            )
        if any(r.relation == "same_source_group" or r.independence == "same_entity" for r in forward):
            return RelationClassification(
                src.snapshot_id, dst.snapshot_id, "syndicated_copy", "same_entity",
                "same_source_group", "explicit_same_source_group",
            )
        if any(r.relation == "derives_from" for r in forward):
            kind = "quote" if src.category == "secondary_quotation" else "syndicated_copy"
            return RelationClassification(
                src.snapshot_id, dst.snapshot_id, kind, "same_entity",
                "derives_from", "explicit_derives_from",
            )
        if same_source and same_hash:
            return RelationClassification(
                src.snapshot_id, dst.snapshot_id, "original", "same_entity",
                "same_source_group", "same_source_recapture",
            )

    if _is_verbatim_quote(src, dst) and not has_independent_corrob:
        return RelationClassification(
            src.snapshot_id, dst.snapshot_id, "quote", "same_entity",
            "derives_from", "verbatim_excerpt_of_target",
        )

    if has_independent_corrob:
        return RelationClassification(
            src.snapshot_id, dst.snapshot_id, "original", "independent",
            "corroborates", "explicit_independent_corroboration",
        )

    return RelationClassification(
        src.snapshot_id, dst.snapshot_id, "unknown", "unknown", "", "insufficient_evidence"
    )


# ---------------------------------------------------------------------------
# Origin groups + independence group analysis
# ---------------------------------------------------------------------------


def _derived_relation_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()
    return f"{prefix}-{digest[:24]}"


class _UnionFind:
    """Deterministic union-find with lexicographically smallest root."""

    def __init__(self, nodes: Iterable[str]) -> None:
        self._parent = {node: node for node in nodes}

    def find(self, node: str) -> str:
        parent = self._parent
        root = node
        while parent[root] != root:
            root = parent[root]
        while parent[node] != root:
            parent[node], node = root, parent[node]
        return root

    def union(self, left: str, right: str) -> None:
        ra, rb = self.find(left), self.find(right)
        if ra == rb:
            return
        if ra < rb:
            self._parent[rb] = ra
        else:
            self._parent[ra] = rb


def _anchor_key(descriptor: SourceDescriptor) -> tuple[int, int, str, str]:
    """Prefer live originals, then other live captures, over archives/indexes."""
    return (
        0 if descriptor.category == "live_original" else 1,
        1 if descriptor.category in {"archive_snapshot", "index_metadata"} else 0,
        descriptor.fixture_id or descriptor.snapshot_id,
        descriptor.snapshot_id,
    )


@dataclass(frozen=True, slots=True)
class SourceGroup:
    """One origin/lineage group and its disposition relative to the anchor set."""

    group_id: str
    anchor_snapshot_id: str
    snapshot_ids: tuple[str, ...]
    canonical_urls: tuple[str, ...]
    member_kinds: tuple[str, ...]
    role: str = "unknown"

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "group_id",
            "anchor_snapshot_id",
            "snapshot_ids",
            "canonical_urls",
            "member_kinds",
            "role",
        }
    )

    def __post_init__(self) -> None:
        _check_id("group_id", self.group_id)
        _check_id("anchor_snapshot_id", self.anchor_snapshot_id)
        for name in ("snapshot_ids", "canonical_urls", "member_kinds"):
            value = getattr(self, name)
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise InvestigationRelationError(f"{name} must be a sequence")
            if len(value) > _MAX_COLLECTION_ITEMS or (name == "snapshot_ids" and not value):
                raise InvestigationRelationError(f"{name} has an invalid collection size")
            object.__setattr__(self, name, tuple(value))
        if self.anchor_snapshot_id not in self.snapshot_ids:
            raise InvestigationRelationError("anchor_snapshot_id must belong to snapshot_ids")
        if len(set(self.snapshot_ids)) != len(self.snapshot_ids):
            raise InvestigationRelationError("snapshot_ids contains duplicates")
        _check_choice("role", self.role, GROUP_ROLES)

    @property
    def article_count(self) -> int:
        return len(self.snapshot_ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "anchor_snapshot_id": self.anchor_snapshot_id,
            "snapshot_ids": list(self.snapshot_ids),
            "canonical_urls": list(self.canonical_urls),
            "member_kinds": list(self.member_kinds),
            "role": self.role,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SourceGroup":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                group_id=data["group_id"],
                anchor_snapshot_id=data["anchor_snapshot_id"],
                snapshot_ids=data["snapshot_ids"],
                canonical_urls=data["canonical_urls"],
                member_kinds=data["member_kinds"],
                role=data.get("role", "unknown"),
            )
        except KeyError as exc:
            raise InvestigationRelationError(f"SourceGroup missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class RelationAnalysis:
    """Deterministic I4 rollup: article count, independent groups, and I1 edges."""

    article_count: int
    independent_group_count: int
    contradicting_group_count: int
    unknown_group_count: int
    same_origin_copy_count: int
    groups: tuple[SourceGroup, ...] = ()
    classifications: tuple[RelationClassification, ...] = ()
    relations: tuple[SourceRelation, ...] = ()
    schema: str = RELATION_SCHEMA

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "schema",
            "article_count",
            "independent_group_count",
            "contradicting_group_count",
            "unknown_group_count",
            "same_origin_copy_count",
            "groups",
            "classifications",
            "relations",
        }
    )

    def __post_init__(self) -> None:
        if self.schema != RELATION_SCHEMA:
            raise InvestigationRelationError(f"schema must be {RELATION_SCHEMA!r}")
        for name in (
            "article_count",
            "independent_group_count",
            "contradicting_group_count",
            "unknown_group_count",
            "same_origin_copy_count",
        ):
            _check_count(name, getattr(self, name))
        for name in ("groups", "classifications", "relations"):
            value = getattr(self, name)
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise InvestigationRelationError(f"{name} must be a sequence")
            object.__setattr__(self, name, tuple(value))

        if self.independent_group_count + self.contradicting_group_count + self.unknown_group_count != len(self.groups):
            raise InvestigationRelationError(
                "independent + contradicting + unknown group counts must equal len(groups)"
            )
        if self.same_origin_copy_count != max(0, self.article_count - len(self.groups)):
            raise InvestigationRelationError(
                "same_origin_copy_count must equal article_count - origin_group_count"
            )
        if self.article_count > 0 and self.independent_group_count < 1:
            raise InvestigationRelationError(
                "non-empty analysis must retain at least one corroborating origin group"
            )
        if self.article_count == 0 and (self.groups or self.independent_group_count):
            raise InvestigationRelationError("empty analysis must have zero groups")

        if any(not isinstance(c, RelationClassification) for c in self.classifications):
            raise InvestigationRelationError(
                "classifications entries must be RelationClassification instances"
            )
        if any(not isinstance(r, SourceRelation) for r in self.relations):
            raise InvestigationRelationError("relations entries must be SourceRelation instances")
        role_counts = {role: 0 for role in GROUP_ROLES}
        seen_snapshots: set[str] = set()
        for group in self.groups:
            if not isinstance(group, SourceGroup):
                raise InvestigationRelationError("groups entries must be SourceGroup instances")
            role_counts[group.role] += 1
            seen_snapshots.update(group.snapshot_ids)
        if role_counts["corroborating"] != self.independent_group_count or (
            role_counts["contradicting"] != self.contradicting_group_count
        ) or role_counts["unknown"] != self.unknown_group_count:
            raise InvestigationRelationError("group roles do not match summary counts")
        if len(seen_snapshots) != self.article_count:
            raise InvestigationRelationError("group membership does not cover article_count")

    @property
    def origin_group_count(self) -> int:
        return len(self.groups)

    def group_for_snapshot(self, snapshot_id: str) -> SourceGroup:
        for group in self.groups:
            if snapshot_id in group.snapshot_ids:
                return group
        raise InvestigationRelationError(f"unknown snapshot_id {snapshot_id!r}")

    def effective_relations(self) -> tuple[SourceRelation, ...]:
        """I1-ready relations including auto-derived same-origin star edges."""
        return self.relations

    def to_summary_dict(self) -> dict[str, int]:
        """Compact counts for I5 report/JSON embedding."""
        return {
            "article_count": self.article_count,
            "independent_group_count": self.independent_group_count,
            "origin_group_count": len(self.groups),
            "same_origin_copy_count": self.same_origin_copy_count,
            "contradicting_group_count": self.contradicting_group_count,
            "unknown_group_count": self.unknown_group_count,
        }

    def format_summary(self) -> str:
        """Single-line human-readable summary exposing both required counts."""
        return (
            f"article_count={self.article_count} "
            f"independent_group_count={self.independent_group_count} "
            f"(origin_groups={len(self.groups)}, "
            f"same_origin_copies={self.same_origin_copy_count}, "
            f"contradicting_groups={self.contradicting_group_count}, "
            f"unknown_groups={self.unknown_group_count})"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "article_count": self.article_count,
            "independent_group_count": self.independent_group_count,
            "contradicting_group_count": self.contradicting_group_count,
            "unknown_group_count": self.unknown_group_count,
            "same_origin_copy_count": self.same_origin_copy_count,
            "groups": [g.to_dict() for g in self.groups],
            "classifications": [c.to_dict() for c in self.classifications],
            "relations": [r.to_dict() for r in self.relations],
        }

    def to_canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RelationAnalysis":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        raw_groups = _require_object_list(cls.__name__, "groups", data.get("groups", ()))
        raw_classes = _require_object_list(
            cls.__name__, "classifications", data.get("classifications", ())
        )
        raw_relations = _require_object_list(
            cls.__name__, "relations", data.get("relations", ())
        )
        try:
            return cls(
                article_count=data["article_count"],
                independent_group_count=data["independent_group_count"],
                contradicting_group_count=data["contradicting_group_count"],
                unknown_group_count=data["unknown_group_count"],
                same_origin_copy_count=data["same_origin_copy_count"],
                groups=tuple(SourceGroup.from_dict(g) for g in raw_groups),
                classifications=tuple(
                    RelationClassification.from_dict(c) for c in raw_classes
                ),
                relations=tuple(SourceRelation.from_dict(r) for r in raw_relations),
                schema=data.get("schema", RELATION_SCHEMA),
            )
        except KeyError as exc:
            raise InvestigationRelationError(f"RelationAnalysis missing field {exc}") from exc
        except InvestigationContractError as exc:
            if isinstance(exc, InvestigationRelationError):
                raise
            raise InvestigationRelationError(f"invalid nested relation: {exc}") from exc

    @classmethod
    def from_canonical_bytes(cls, payload: bytes) -> "RelationAnalysis":
        if not isinstance(payload, bytes) or len(payload) > 4_194_304:
            raise InvestigationRelationError("relation analysis payload exceeds size limit")
        try:
            text = payload.decode("utf-8")
            data = json.loads(
                text,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_non_finite,
            )
        except InvestigationRelationError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
            raise InvestigationRelationError(f"invalid relation analysis JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise InvestigationRelationError("relation analysis payload must be a JSON object")
        return cls.from_dict(data)


def _supplement_i1_relations(
    explicit: tuple[SourceRelation, ...],
    stars: list[tuple[str, str, str]],
) -> tuple[SourceRelation, ...]:
    """Mirror I2's explicit-lineage check and append missing same-origin stars."""
    explicit_parent: dict[str, str] = {}

    def _find(sid: str) -> str:
        explicit_parent.setdefault(sid, sid)
        root = sid
        while explicit_parent[root] != root:
            root = explicit_parent[root]
        while explicit_parent[sid] != root:
            explicit_parent[sid], sid = root, explicit_parent[sid]
        return root

    for relation in explicit:
        if (
            relation.relation in {"same_source_group", "derives_from"}
            or relation.independence == "same_entity"
        ):
            left, right = _find(relation.from_snapshot), _find(relation.to_snapshot)
            if left != right:
                explicit_parent[right] = left

    used_ids = {r.relation_id for r in explicit}
    supplemented = list(explicit)
    for member_sid, anchor_sid, basis in sorted(stars):
        if _find(member_sid) == _find(anchor_sid):
            continue
        relation_id = _derived_relation_id("auto-origin", member_sid, anchor_sid)
        if relation_id in used_ids:
            raise InvestigationRelationError(
                f"auto-derived relation_id collision for {member_sid} -> {anchor_sid}"
            )
        used_ids.add(relation_id)
        explicit_parent[_find(member_sid)] = _find(anchor_sid)
        supplemented.append(
            SourceRelation(
                relation_id=relation_id,
                from_snapshot=member_sid,
                to_snapshot=anchor_sid,
                relation="same_source_group",
                independence="same_entity",
                note=f"I4 auto-derived same-origin star ({basis})",
            )
        )
    return tuple(sorted(supplemented, key=lambda r: r.relation_id))


def analyze_sources(
    sources: Iterable[SourceDescriptor | SourceSnapshot],
    relations: Iterable[SourceRelation] = (),
    *,
    anchor_snapshot_id: str | None = None,
) -> RelationAnalysis:
    """Partition captured sources into origin groups and count independent groups.

    Pure and deterministic regardless of input ordering.  Runs in O(N α(N) + R)
    for URL/hash/lineage grouping, plus a deterministically bounded verbatim
    quote scan (skipped above ``_MAX_QUOTE_SCAN_PAIRS`` rather than going
    quadratic).
    """
    if isinstance(sources, (str, bytes)):
        raise InvestigationRelationError("sources must be a sequence of descriptors/snapshots")
    descriptors = tuple(_coerce_descriptor(item) for item in sources)
    if len(descriptors) > _MAX_COLLECTION_ITEMS:
        raise InvestigationRelationError(f"sources exceeds {_MAX_COLLECTION_ITEMS} items")
    by_id: dict[str, SourceDescriptor] = {}
    for descriptor in descriptors:
        sid = descriptor.snapshot_id
        if sid in by_id:
            raise InvestigationRelationError(f"duplicate snapshot_id {sid!r}")
        by_id[sid] = descriptor
    snapshot_map = {sid: d.snapshot for sid, d in by_id.items()}
    explicit = _validate_relations(relations, snapshot_map)

    for descriptor in descriptors:
        target = descriptor.declared_target
        if target and target not in by_id:
            raise InvestigationRelationError(
                f"descriptor {descriptor.snapshot_id} declares unknown target {target!r}"
            )

    ordered = tuple(sorted(descriptors, key=lambda d: d.snapshot_id))
    uf = _UnionFind(by_id)

    # Phase A: hard origin signals — shared source_id, canonical URL keys, content hash.
    by_source: dict[str, str] = {}
    by_url: dict[str, str] = {}
    by_hash: dict[str, str] = {}
    for descriptor in ordered:
        sid = descriptor.snapshot_id
        if descriptor.snapshot.source_id:
            uf.union(sid, by_source.setdefault(descriptor.snapshot.source_id, sid))
        for key in sorted(descriptor.url_keys()):
            uf.union(sid, by_url.setdefault(key, sid))
        if descriptor.snapshot.content_hash:
            uf.union(sid, by_hash.setdefault(descriptor.snapshot.content_hash, sid))

    # Explicit I1 lineage/grouping edges and explicit I4 same-origin declarations.
    for relation in explicit:
        if (
            relation.relation in {"same_source_group", "derives_from"}
            or relation.independence == "same_entity"
        ):
            uf.union(relation.from_snapshot, relation.to_snapshot)
    for descriptor in ordered:
        if not descriptor.declared_target:
            continue
        if descriptor.declared_kind in SAME_ORIGIN_KINDS or (
            descriptor.declared_kind == "original"
            and descriptor.declared_independence == "same_entity"
        ):
            uf.union(descriptor.snapshot_id, descriptor.declared_target)

    # Phase B: bounded soft verbatim-quote scan for still-unlinked singletons
    # against primary captures.  Explicit independent corroboration overrides it.
    independent_pairs = {
        frozenset((r.from_snapshot, r.to_snapshot))
        for r in explicit
        if r.relation == "corroborates" and r.independence == "independent"
    }
    for descriptor in ordered:
        if descriptor.declared_kind == "original" and descriptor.declared_target:
            if descriptor.declared_independence == "independent":
                independent_pairs.add(
                    frozenset((descriptor.snapshot_id, descriptor.declared_target))
                )

    # Exact singleton filter in O(N) using component sizes.
    component_sizes: dict[str, int] = {}
    for descriptor in ordered:
        root = uf.find(descriptor.snapshot_id)
        component_sizes[root] = component_sizes.get(root, 0) + 1
    singletons = [d for d in ordered if component_sizes[uf.find(d.snapshot_id)] == 1]
    primaries = [
        d for d in ordered if d.snapshot.kind == "primary" and (d.payload or d.snapshot.excerpt)
    ]
    if singletons and primaries and len(singletons) * len(primaries) <= _MAX_QUOTE_SCAN_PAIRS:
        for src in singletons:
            if src.declared_kind == "original":
                continue
            if not src.snapshot.excerpt or len(src.snapshot.excerpt.strip()) < MIN_QUOTE_EXCERPT_CHARS:
                continue
            matched_roots: set[str] = set()
            for dst in primaries:
                if src.snapshot_id == dst.snapshot_id:
                    continue
                if frozenset((src.snapshot_id, dst.snapshot_id)) in independent_pairs:
                    continue
                if _is_verbatim_quote(src, dst):
                    matched_roots.add(uf.find(dst.snapshot_id))
            # Only merge when the verbatim quote identifies a unique origin
            # component; text shared by multiple independent primaries is
            # ambiguous and must remain unknown rather than picked arbitrarily.
            if len(matched_roots) == 1:
                uf.union(src.snapshot_id, next(iter(matched_roots)))

    # Enforce dedup invariant: explicit independent corroboration must span origin groups.
    for pair in sorted(independent_pairs, key=lambda p: sorted(p)):
        left, right = sorted(pair)
        if uf.find(left) == uf.find(right):
            raise InvestigationRelationError(
                f"declares independent corroboration between same-origin snapshots {left} and {right}"
            )

    # Build origin groups and star classifications to each group's anchor.
    members_by_root: dict[str, list[SourceDescriptor]] = {}
    for descriptor in ordered:
        members_by_root.setdefault(uf.find(descriptor.snapshot_id), []).append(descriptor)

    components: list[tuple[SourceGroup, str]] = []
    stars: list[tuple[str, str, str]] = []
    classifications: list[RelationClassification] = []
    anchor_choice: list[tuple[tuple[int, int, str, str], str]] = []

    for members in members_by_root.values():
        anchor = min(members, key=_anchor_key)
        group_id = _derived_relation_id("grp", anchor.snapshot_id)
        canonical_urls = tuple(sorted(set().union(*(m.url_keys() for m in members))))
        member_kinds: list[str] = []
        for member in members:
            if member.snapshot_id == anchor.snapshot_id:
                continue
            cls = classify_relation(member, anchor, relations=explicit)
            if cls.kind == "unknown":
                cls = RelationClassification(
                    member.snapshot_id, anchor.snapshot_id, "syndicated_copy",
                    "same_entity", "same_source_group", "transitive_origin_component",
                )
            classifications.append(cls)
            member_kinds.append(cls.kind)
            stars.append((member.snapshot_id, anchor.snapshot_id, cls.basis))
        group = SourceGroup(
            group_id=group_id,
            anchor_snapshot_id=anchor.snapshot_id,
            snapshot_ids=tuple(sorted(m.snapshot_id for m in members)),
            canonical_urls=canonical_urls,
            member_kinds=tuple(sorted(set(member_kinds))),
            role="unknown",
        )
        components.append((group, anchor.snapshot_id))
        anchor_choice.append((_anchor_key(anchor), group_id))

    snapshot_to_group = {
        sid: g.group_id for g, _ in components for sid in g.snapshot_ids
    }
    if not components:
        return RelationAnalysis(
            article_count=0,
            independent_group_count=0,
            contradicting_group_count=0,
            unknown_group_count=0,
            same_origin_copy_count=0,
        )

    if anchor_snapshot_id is not None:
        if anchor_snapshot_id not in snapshot_to_group:
            raise InvestigationRelationError(f"unknown anchor_snapshot_id {anchor_snapshot_id!r}")
        anchor_group_id = snapshot_to_group[anchor_snapshot_id]
    else:
        anchor_group_id = min(anchor_choice)[1]

    contradiction_pairs: set[frozenset[str]] = set()
    independent_adj: dict[str, set[str]] = {g.group_id: set() for g, _ in components}
    declared_edges: list[SourceRelation] = []

    def _link_independent(left_sid: str, right_sid: str) -> None:
        gl, gr = snapshot_to_group[left_sid], snapshot_to_group[right_sid]
        if gl != gr:
            independent_adj[gl].add(gr)
            independent_adj[gr].add(gl)

    for relation in explicit:
        gl = snapshot_to_group[relation.from_snapshot]
        gr = snapshot_to_group[relation.to_snapshot]
        if relation.relation == "contradicts" and gl != gr:
            contradiction_pairs.add(frozenset((gl, gr)))
        elif relation.relation == "corroborates" and relation.independence == "independent":
            _link_independent(relation.from_snapshot, relation.to_snapshot)

    for descriptor in ordered:
        if not descriptor.declared_kind or not descriptor.declared_target:
            continue
        target = descriptor.declared_target
        projected = classify_relation(descriptor, by_id[target], relations=explicit).to_source_relation()
        if projected is not None and all(
            (r.from_snapshot, r.to_snapshot, r.relation, r.independence)
            != (projected.from_snapshot, projected.to_snapshot, projected.relation, projected.independence)
            for r in explicit
        ):
            declared_edges.append(projected)
        if descriptor.declared_kind == "contradiction":
            gl, gr = snapshot_to_group[descriptor.snapshot_id], snapshot_to_group[target]
            if gl != gr:
                contradiction_pairs.add(frozenset((gl, gr)))
        elif descriptor.declared_kind == "original" and descriptor.declared_independence == "independent":
            _link_independent(descriptor.snapshot_id, target)

    # BFS from anchor group across affirmative independent edges; contradictions
    # with any group already in the corroborating set block admission.
    corroborating: set[str] = {anchor_group_id}
    queue = [anchor_group_id]
    while queue:
        current = queue.pop(0)
        for nxt in sorted(independent_adj[current]):
            if nxt in corroborating:
                continue
            if any(frozenset((nxt, member)) in contradiction_pairs for member in corroborating):
                continue
            corroborating.add(nxt)
            queue.append(nxt)

    final_groups: list[SourceGroup] = []
    for group, _ in components:
        if group.group_id in corroborating:
            role = "corroborating"
        elif any(
            frozenset((group.group_id, member)) in contradiction_pairs
            for member in corroborating
        ):
            role = "contradicting"
        else:
            role = "unknown"
        final_groups.append(replace(group, role=role))
    final_groups.sort(key=lambda g: g.group_id)

    all_explicit = tuple(
        sorted(
            (*explicit, *declared_edges),
            key=lambda r: r.relation_id,
        )
    )
    # Guard against relation_id collisions between declared edges and explicit ones.
    if len({r.relation_id for r in all_explicit}) != len(all_explicit):
        raise InvestigationRelationError("declared relation_id collides with explicit relation_id")
    effective = _supplement_i1_relations(all_explicit, stars)

    return RelationAnalysis(
        article_count=len(ordered),
        independent_group_count=sum(1 for g in final_groups if g.role == "corroborating"),
        contradicting_group_count=sum(1 for g in final_groups if g.role == "contradicting"),
        unknown_group_count=sum(1 for g in final_groups if g.role == "unknown"),
        same_origin_copy_count=len(ordered) - len(final_groups),
        groups=tuple(final_groups),
        classifications=tuple(
            sorted(classifications, key=lambda c: (c.from_snapshot, c.to_snapshot))
        ),
        relations=effective,
    )


def analyze_bundle(
    bundle: FixtureBundle,
    *,
    extra_relations: Iterable[SourceRelation] = (),
    anchor_snapshot_id: str | None = None,
) -> RelationAnalysis:
    """Analyze all captured fixtures in an I2 :class:`FixtureBundle`."""
    if not isinstance(bundle, FixtureBundle):
        raise InvestigationRelationError("bundle must be a FixtureBundle")
    descriptors = tuple(
        SourceDescriptor.from_fixture(fixture)
        for fixture in bundle.fixtures
        if fixture.snapshot is not None
    )
    if isinstance(extra_relations, (str, bytes)):
        raise InvestigationRelationError("extra_relations must be a sequence of SourceRelation")
    return analyze_sources(
        descriptors,
        (*bundle.relations, *tuple(extra_relations)),
        anchor_snapshot_id=anchor_snapshot_id,
    )


def analyze_report(
    report: InvestigationReport,
    *,
    claim_id: str | None = None,
    descriptors: Iterable[SourceDescriptor] = (),
    anchor_snapshot_id: str | None = None,
) -> RelationAnalysis:
    """Analyze an I1 :class:`InvestigationReport` (optionally scoped to one claim).

    When ``claim_id`` is supplied, only snapshots cited by evidence items owned
    by that claim are counted, and only relations whose endpoints are both in
    that cited set are applied (induced-subgraph semantics: no independence is
    inferred through uncited bridge snapshots).  Optional ``descriptors``
    supply I2 provenance (``canonical_url``, ``category``, verified ``payload``)
    or explicit I4 declarations for report snapshots; matching ``snapshot_id``
    entries must agree on ``uri``, ``source_id``, and ``content_hash``.
    """
    if not isinstance(report, InvestigationReport):
        raise InvestigationRelationError("report must be an InvestigationReport")
    if isinstance(descriptors, (str, bytes)):
        raise InvestigationRelationError("descriptors must be a sequence of SourceDescriptor")
    hint_map: dict[str, SourceDescriptor] = {}
    for descriptor in descriptors:
        if not isinstance(descriptor, SourceDescriptor):
            raise InvestigationRelationError("descriptors entries must be SourceDescriptor")
        if descriptor.snapshot_id in hint_map:
            raise InvestigationRelationError(f"duplicate descriptor {descriptor.snapshot_id!r}")
        hint_map[descriptor.snapshot_id] = descriptor

    scoped_ids: set[str] | None = None
    if claim_id is not None:
        claim = next((c for c in report.claims if c.claim_id == claim_id), None)
        if claim is None:
            raise InvestigationRelationError(f"unknown claim_id {claim_id!r}")
        scoped_ids = {
            sid
            for evidence in report.evidences
            if evidence.claim_id == claim_id
            for sid in evidence.snapshot_ids
        }

    sources: list[SourceDescriptor] = []
    for snapshot in report.snapshots:
        if scoped_ids is not None and snapshot.snapshot_id not in scoped_ids:
            continue
        hint = hint_map.get(snapshot.snapshot_id)
        if hint is None:
            sources.append(SourceDescriptor.from_snapshot(snapshot))
            continue
        if (
            hint.snapshot.uri != snapshot.uri
            or hint.snapshot.source_id != snapshot.source_id
            or hint.snapshot.content_hash != snapshot.content_hash
        ):
            raise InvestigationRelationError(
                f"descriptor {snapshot.snapshot_id} conflicts with report snapshot"
            )
        sources.append(replace(hint, snapshot=snapshot))

    if anchor_snapshot_id is None and scoped_ids and sources:
        # Prefer a primary snapshot as the claim's corroboration anchor.
        anchor_snapshot_id = min(
            sources,
            key=lambda d: (
                0 if d.snapshot.kind == "primary" else 1,
                d.snapshot.captured_at,
                d.snapshot_id,
            ),
        ).snapshot_id

    scoped_relations = (
        report.relations
        if scoped_ids is None
        else tuple(
            r
            for r in report.relations
            if r.from_snapshot in scoped_ids and r.to_snapshot in scoped_ids
        )
    )
    return analyze_sources(
        sources,
        scoped_relations,
        anchor_snapshot_id=anchor_snapshot_id,
    )


__all__ = [
    "DEFAULT_PORTS",
    "GROUP_ROLES",
    "MIN_QUOTE_EXCERPT_CHARS",
    "RELATION_KINDS",
    "RELATION_SCHEMA",
    "SAME_ORIGIN_KINDS",
    "TRACKING_QUERY_PARAMS",
    "TRACKING_QUERY_PREFIXES",
    "InvestigationRelationError",
    "RelationAnalysis",
    "RelationClassification",
    "SourceDescriptor",
    "SourceGroup",
    "analyze_bundle",
    "analyze_report",
    "analyze_sources",
    "canonicalize_url",
    "classify_relation",
    "is_tracking_param",
    "try_canonicalize_url",
]
