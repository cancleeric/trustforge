"""Offline unit and #1115 contract tests for PostgresLearningEventStore (#1114).

Uses a stateful in-memory PostgreSQL test double that enforces the exact
``docs/db-steps/gcp-learning-events/migration.sql`` (#1115) constraints
(PK ``identity``, ``UNIQUE (logical_key, revision)``, logical-key regex, and
``ck_learning_events_envelope_binding``).  No live DB, Docker, or network.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
import re
from types import SimpleNamespace
from typing import Any

import pytest

from trustforge import three_track_wiring
from trustforge.analysis_flow import AnalysisFlow
from trustforge.analysis_quality_emission import emit_analysis_quality_event
from trustforge.delayed_outcome_pg import PostgresDelayedOutcomeStore
from trustforge.ingestion.base import Document
from trustforge.learning_event_contract import (
    LearningEvent,
    LearningEventError,
    canonical_identity,
    canonical_integrity_checksum,
    deserialize_learning_event,
    make_learning_event,
    serialize_learning_event,
)
from trustforge.learning_event_store import FileLearningEventStore
from trustforge.pg_learning_event_store import (
    BACKEND_ENV,
    LearningEventBackendConfigError,
    PostgresLearningEventStore,
    PostgresLearningEventStoreConfigError,
    PostgresLearningEventStoreError,
    PostgresLearningEventStoreTransientError,
    learning_event_logical_key,
    resolve_learning_event_backend,
)

UTC = timezone.utc
TENANT = three_track_wiring.DEFAULT_TENANT_ID
OTHER_TENANT = "other-tenant"
_LOGICAL_KEY_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_FORBIDDEN_RUNTIME_SQL = re.compile(
    r"\b(CREATE|ALTER|DROP|UPDATE|DELETE|TRUNCATE|GRANT|REVOKE)\b", re.IGNORECASE
)


@pytest.fixture(autouse=True)
def _reset_expected_log_throttle():
    three_track_wiring._EXPECTED_LOG_LAST.clear()
    yield
    three_track_wiring._EXPECTED_LOG_LAST.clear()


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(UTC)
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _quality_event(
    analysis_id: str,
    available: datetime,
    *,
    tenant_id: str = TENANT,
    question: str = "BTC 會上漲嗎？",
    partial: bool = False,
) -> LearningEvent:
    ts = _iso(available)
    evidence = [
        {
            "source": "source-a",
            "fetched_at": ts,
            "content_reference": "https://a.test/btc",
            "related_claim": "BTC 市場成交量保持穩定",
            "schema_version": "evidence.v1",
            "trust": 0.5,
        }
    ]
    snapshot = {
        "analysis_id": analysis_id,
        "run_id": f"job-{analysis_id}",
        "question_id": f"real-question-{hashlib.sha256(question.encode('utf-8')).hexdigest()[:16]}",
        "answer_id": f"ans-{analysis_id}",
        "evidence_snapshot_id": canonical_integrity_checksum(evidence),
        "evidence_snapshot": evidence,
        "question": question,
        "tenant_id": tenant_id,
        "coin": "BTC",
        "mode": "short",
        "question_type": "direction",
        "event_time": ts,
        "available_time": ts,
        "as_of_time": ts,
        "source_available_times": [ts],
        "provenance": {"source": "analysis-flow", "collector": "unit-test", "observed_at": ts},
        "confidence": {"raw": 0.6, "calibrated": 0.55},
        "decision": {"direction": "neutral" if partial else "bullish", "state": "hold"},
        "evidence_stats": {
            "supporting_count": 1,
            "contrarian_count": 0,
            "evidence_count": 1,
            "average_trust": 0.5,
            "independent_source_count": 1,
            "source_distribution": {"source-a": 1},
        },
        "quality": {
            "freshness": "ok",
            "conflict": "low",
            "missingness": 0.0,
            "completeness": "incomplete" if partial else "complete",
        },
        "versions": {
            "contract": "analysis-quality.v1",
            "schema": "analysis-quality.v1",
            "kernel": "learning-event.v1",
            "scoring": "score-v1",
            "evidence": "evidence-v1",
            "prompt": "prompt-v1",
            "model": "model-v1",
            "policy": "policy-v1",
            "rule": "rule-v1",
        },
        "stage_metrics": [
            {
                "stage": "kernel",
                "latency_ms": 10,
                "status": "complete",
                "attempts": 1,
                "failure": None,
            }
        ],
        "failure": {
            "status": "complete",
            "failed_stage": None,
            "code": None,
            "message": None,
            "retryable": False,
        },
    }
    pit = {
        "event_time": ts,
        "available_time": ts,
        "as_of_time": ts,
        "source_available_times": [ts],
    }
    prov = {"source": "analysis-flow", "collector": "unit-test", "observed_at": ts}
    if partial:
        snapshot["failure"] = {
            "status": "partial",
            "failed_stage": "claim_extraction",
            "code": "analysis_job_failed",
            "message": "simulated failure",
            "retryable": False,
        }
        snapshot["stage_metrics"] = [
            {
                "stage": "claim_extraction",
                "latency_ms": 0,
                "status": "failed",
                "attempts": 1,
                "failure": {"code": "analysis_job_failed", "message": "simulated failure"},
            }
        ]
    sink = _CollectSink()
    emit_analysis_quality_event(
        snapshot, trusted_tenant_id=tenant_id, trusted_pit=pit, trusted_provenance=prov,
        sink=sink,
    )
    assert sink.event is not None
    return sink.event


class _CollectSink:
    def __init__(self) -> None:
        self.event: LearningEvent | None = None

    def append(self, event: LearningEvent) -> str:
        self.event = event
        return "created"


def _outcome_event(
    prediction: LearningEvent,
    horizon: str,
    labeled_at: datetime,
    *,
    maturity: str = "labeled",
    as_of: datetime | None = None,
) -> LearningEvent:
    """Build a #1115-shaped ``delayed_outcome`` revision for cross-writer tests."""

    as_of = as_of if as_of is not None else labeled_at
    ts = _iso(labeled_at)
    as_of_ts = _iso(as_of)
    prediction_id = str(prediction.payload["analysis_id"])
    identity_inputs = {
        "tenant_id": prediction.tenant_id,
        "prediction_id": prediction_id,
        "horizon": horizon,
        "contract_version": "delayed-outcome.v1",
        "market_data_variant": "as_first_known",
        "market_data_revision": "mkt-rev-1",
        "outcome_version": 1,
    }
    outcome_id = "sha256:" + hashlib.sha256(
        json.dumps(
            identity_inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    ).hexdigest()
    price_available = str(prediction.available_time)
    labeled = maturity == "labeled"
    payload = {
        "event_type": "delayed-outcome.v1",
        "classification": "non_evidentiary_outcome",
        "eligible_as_evidence": False,
        "outcome_id": outcome_id,
        "analysis_id": prediction_id,
        "prediction_id": prediction_id,
        "identity_inputs": identity_inputs,
        "source_event_identity": prediction.identity,
        "horizon": horizon,
        "contract_version": "delayed-outcome.v1",
        "market_data_variant": "as_first_known",
        "market_data_revision": "mkt-rev-1",
        "outcome_version": 1,
        "maturity": maturity,
        "status": maturity,
        "reason_code": None,
        "start_session": "2026-12-11",
        "target_session": "2026-12-12",
        "matures_at": _iso(_parse(prediction.available_time) + timedelta(hours=12)),
        "labeled_at": ts,
        "canonical_as_of": as_of_ts,
        "supersedes_outcome_id": None,
        "lineage": None,
        "return_pct": 1.5 if labeled else None,
        "direction_sign": 1 if labeled else None,
        "directional_return_pct": 1.5 if labeled else None,
        "risk_abs_move_pct": 1.5 if labeled else None,
        "risk_downside_pct": 0.0 if labeled else None,
        "hit": True if labeled else None,
    }
    source_record = {
        "fixture_only": False,
        "authority_id": "unit-test-authority",
        "analysis_identity": prediction.identity,
        "prediction_direction": str(prediction.payload["decision"]["direction"]),
        "calendar_id": "24x7-utc",
        "identity_inputs": identity_inputs,
        "selected_prices": {
            "start": {"available_at": price_available, "adjusted_close": "60000.00000000"},
            "target": {"available_at": price_available, "adjusted_close": "60900.00000000"},
        },
        "payload_checksum": canonical_integrity_checksum(payload),
    }
    return make_learning_event(
        kind="delayed_outcome",
        tenant_id=prediction.tenant_id,
        entity_id=outcome_id,
        revision=1,
        event_time=str(prediction.event_time),
        available_time=ts,
        as_of_time=as_of_ts,
        provenance={
            "source": "delayed-outcome-runner",
            "collector": "trustforge",
            "observed_at": ts,
            "tenant_id": prediction.tenant_id,
            "version": "delayed-outcome.v1",
            "source_record": source_record,
            "checksum": canonical_integrity_checksum(source_record),
        },
        payload=payload,
    )


# --------------------------------------------------------------------------- #
# Stateful PostgreSQL test double enforcing #1115 migration.sql constraints
# --------------------------------------------------------------------------- #

class _FakePgError(Exception):
    def __init__(self, sqlstate: str, message: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


class _FakeCursor:
    def __init__(self, rows: list[tuple[Any, ...]] = (), rowcount: int = 0) -> None:
        self._rows = list(rows)
        self.rowcount = rowcount

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


def _pg_jsonb_roundtrip(raw: str) -> dict[str, Any]:
    """Simulate PostgreSQL ``JSONB numeric`` normalization on large floats."""

    def _convert(value: Any) -> Any:
        if isinstance(value, Decimal):
            if value.as_tuple().exponent == 0:
                return int(value)
            if value == value.to_integral_value() and abs(value) >= Decimal("1e15"):
                return int(value)
            return float(value)
        if isinstance(value, list):
            return [_convert(item) for item in value]
        if isinstance(value, dict):
            return {key: _convert(item) for key, item in value.items()}
        return value

    return _convert(json.loads(raw, parse_float=Decimal, parse_int=Decimal))


class _LearningEventsDb:
    """In-memory ``trustforge.learning_events`` with #1115 CHECK/PK/UNIQUE rules."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.sql_log: list[str] = []
        self.missing_table = False
        self.deny_privilege = False
        self.fail_with: Exception | None = None
        self.connect_calls = 0

    def connect(self) -> "_FakeConnection":
        self.connect_calls += 1
        return _FakeConnection(self)

    def _check_ready(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        if self.missing_table:
            raise _FakePgError("42P01", 'relation "trustforge.learning_events" does not exist')
        if self.deny_privilege:
            raise _FakePgError("42501", "permission denied for table learning_events")

    def insert(self, params: tuple[Any, ...]) -> int:
        (identity, tenant_id, kind, entity_id, revision, logical_key, available_time, event_json) = params
        if isinstance(event_json, str):
            event_json = _pg_jsonb_roundtrip(event_json)
        at_dt = _parse(available_time)
        # ck_learning_events_envelope_binding + column CHECKs (#1115 migration.sql)
        if not (
            isinstance(identity, str) and 1 <= len(identity) <= 1024
            and isinstance(tenant_id, str) and 1 <= len(tenant_id) <= 256
            and kind in {
                "evidentiary", "historical_non_evidentiary", "delayed_outcome",
                "human_gold_label", "candidate_diagnostic",
            }
            and isinstance(entity_id, str) and 1 <= len(entity_id) <= 1024
            and type(revision) is int and 1 <= revision <= 9223372036854775807
            and isinstance(logical_key, str) and _LOGICAL_KEY_RE.fullmatch(logical_key)
            and isinstance(event_json, dict)
            and event_json.get("identity") == identity
            and event_json.get("tenant_id") == tenant_id
            and event_json.get("kind") == kind
            and event_json.get("entity_id") == entity_id
            and event_json.get("revision") == revision
            and _parse(event_json.get("available_time")) == at_dt
        ):
            raise _FakePgError("23514", "ck_learning_events_envelope_binding violated")
        if identity in self.rows:
            return 0
        if any(r["logical_key"] == logical_key and r["revision"] == revision for r in self.rows.values()):
            return 0
        self.rows[identity] = {
            "identity": identity,
            "tenant_id": tenant_id,
            "kind": kind,
            "entity_id": entity_id,
            "revision": revision,
            "logical_key": logical_key,
            "available_time": at_dt,
            "event_json": event_json,
        }
        return 1

    def select_predictions_cte(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        bound = _bind_prediction_cte_params(sql, params)
        candidates: list[dict[str, Any]] = []
        for row in self.rows.values():
            if row["kind"] != "historical_non_evidentiary" or row["tenant_id"] != bound["tenant"]:
                continue
            if row["available_time"] > bound["as_of"]:
                continue
            payload = row["event_json"].get("payload") or {}
            if payload.get("event_type") != "analysis-quality.v1":
                continue
            failure = payload.get("failure")
            if failure is not None and (
                not isinstance(failure, dict) or failure.get("status", "complete") != "complete"
            ):
                continue
            if "window_start" in bound:
                if row["available_time"] < bound["window_start"]:
                    continue
                bucket = int(
                    hashlib.md5(row["identity"].encode()).hexdigest()[:7], 16
                ) % bound["buckets"]
                if bucket != bound["bucket_idx"]:
                    continue
            terminal_count = 0
            next_due_at: datetime | None = None
            has_fresh_due = False
            for horizon in bound["horizons"]:
                outcomes = [
                    o for o in self.rows.values()
                    if o["kind"] == "delayed_outcome"
                    and o["tenant_id"] == row["tenant_id"]
                    and o["event_json"]["payload"].get("source_event_identity") == row["identity"]
                    and o["event_json"]["payload"].get("market_data_variant") == bound["variant"]
                    and o["event_json"]["payload"].get("contract_version") == bound["contract"]
                    and o["event_json"]["payload"].get("horizon") == horizon
                ]
                outcomes.sort(key=lambda o: o["revision"], reverse=True)
                latest = outcomes[0] if outcomes else None
                if latest is not None:
                    op = latest["event_json"]["payload"]
                    maturity = op.get("maturity")
                    reason = op.get("reason_code")
                    is_terminal = (maturity == "labeled") or (
                        maturity == "unavailable"
                        and reason != "CALENDAR_GAP"
                        and (reason != "LATE_AFTER_CUTOFF")
                    )
                    if is_terminal:
                        terminal_count += 1
                        continue
                if latest is None or latest["event_json"]["payload"].get("maturity") == "pending":
                    days = {"T+1": 1, "T+7": 7, "T+14": 14}[horizon]
                    due = row["available_time"] + timedelta(days=days)
                    has_fresh_due = True
                else:
                    due = latest["available_time"] + timedelta(hours=1)
                if next_due_at is None or due < next_due_at:
                    next_due_at = due
            candidates.append({
                "identity": row["identity"],
                "available_time": row["available_time"],
                "event_json": row["event_json"],
                "terminal_count": terminal_count,
                "next_due_at": next_due_at,
                "has_fresh_due": has_fresh_due,
            })
        if "SELECT COUNT(*) FROM candidates" in sql:
            due_only = "next_due_at >" in sql
            filtered = [
                c for c in candidates
                if c["terminal_count"] < bound["req_count"]
                and (c["next_due_at"] is None or c["next_due_at"] > bound["as_of"])
            ] if due_only else candidates
            return [(len(filtered),)]
        if "next_due_at <=" in sql:
            filtered = [
                c for c in candidates
                if c["terminal_count"] < bound["req_count"]
                and c["next_due_at"] is not None
                and c["next_due_at"] <= bound["due_cutoff"]
            ]
            filtered.sort(key=lambda c: (
                not c["has_fresh_due"], c["next_due_at"], c["available_time"], c["identity"],
            ))
            return [(c["event_json"],) for c in filtered[: bound["limit"]]]
        filtered = [
            c for c in candidates
            if c["terminal_count"] < bound["req_count"]
            and (c["next_due_at"] is None or c["next_due_at"] > bound["as_of"])
        ]
        filtered.sort(key=lambda c: (c["available_time"], c["identity"]))
        start = bound.get("offset", 0)
        return [(c["event_json"],) for c in filtered[start : start + bound["limit"]]]


def _bind_prediction_cte_params(sql: str, params: tuple[Any, ...]) -> dict[str, Any]:
    parts = sql.split("%s")
    assert len(parts) - 1 == len(params), f"arity mismatch: {len(parts) - 1} vs {len(params)}"
    bound: dict[str, Any] = {}
    for index, value in enumerate(params):
        tail = parts[index][-80:]
        head = parts[index + 1][:40]
        if "unnest(" in tail:
            bound["horizons"] = tuple(value)
        elif "p.tenant_id = " in tail:
            bound["tenant"] = value
        elif "p.available_time <= " in tail:
            bound["as_of"] = _parse(value)
        elif "p.available_time >= " in tail:
            assert head.startswith("::timestamptz")
            bound["window_start"] = _parse(value) - timedelta(days=params[index + 1])
        elif "* INTERVAL '1 day')" in head:
            pass
        elif "BIT(28)::INT, " in tail:
            bound["buckets"] = value
        elif "MOD(" in parts[max(0, index - 1)] and tail.strip() == ") =":
            bound["bucket_idx"] = value
        elif "terminal_count < " in tail:
            bound["req_count"] = value
        elif "next_due_at <= " in tail:
            bound["due_cutoff"] = _parse(value)
        elif "next_due_at > " in tail:
            bound["as_of"] = _parse(value)
        elif "OFFSET " in tail:
            bound["offset"] = value
        elif "LIMIT " in tail:
            bound["limit"] = value
        elif "market_data_variant' = " in tail or " = 'as_first_known'" in head:
            bound["variant"] = value
        elif "contract_version' = " in tail:
            bound["contract"] = value
        else:
            raise AssertionError(f"unbound placeholder #{index}: ...{tail!r} %s {head!r}...")
    return bound


class _FakeConnection:
    def __init__(self, db: _LearningEventsDb) -> None:
        self._db = db

    def __enter__(self) -> "_FakeConnection":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeCursor:
        normalized = " ".join(sql.split())
        self._db.sql_log.append(normalized)
        assert not _FORBIDDEN_RUNTIME_SQL.search(normalized), f"DDL/mutation forbidden: {normalized}"
        assert normalized.count("%s") == len(params), (
            f"placeholder/param arity mismatch: {normalized.count('%s')} vs {len(params)}"
        )
        assert not any(isinstance(p, dict) for p in params), (
            f"psycopg cannot adapt dict parameter without Jsonb: {normalized}"
        )
        self._db._check_ready()
        if normalized.startswith("INSERT INTO trustforge.learning_events"):
            return _FakeCursor(rowcount=self._db.insert(tuple(params)))
        if normalized.startswith("WITH req AS"):
            return _FakeCursor(rows=self._db.select_predictions_cte(normalized, tuple(params)))
        if "WHERE identity = %s" in normalized:
            row = next(
                (r for r in self._db.rows.values() if r["identity"] == params[0]), None
            )
            if row is None:
                return _FakeCursor()
            if normalized.startswith("SELECT event_json"):
                return _FakeCursor([(row["event_json"],)])
            return _FakeCursor([_envelope_tuple(row)])
        if "WHERE logical_key = %s AND revision = %s" in normalized:
            match = next(
                (r for r in self._db.rows.values()
                 if r["logical_key"] == params[0] and r["revision"] == params[1]),
                None,
            )
            if match is None:
                return _FakeCursor()
            if normalized.startswith("SELECT event_json"):
                return _FakeCursor([(match["event_json"],)])
            return _FakeCursor([_envelope_tuple(match)])
        if "WHERE tenant_id = %s ORDER BY available_time ASC, identity ASC" in normalized:
            assert "LIMIT %s" in normalized, "replay must be bounded by SQL LIMIT"
            limit = params[1]
            assert type(limit) is int and limit > 0
            rows = sorted(
                (r for r in self._db.rows.values() if r["tenant_id"] == params[0]),
                key=lambda r: (r["available_time"], r["identity"]),
            )[:limit]
            return _FakeCursor([_envelope_tuple(r) for r in rows])
        raise AssertionError(f"unexpected SQL: {normalized}")


def _envelope_tuple(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        row["identity"], row["tenant_id"], row["kind"], row["entity_id"],
        row["revision"], row["logical_key"], row["available_time"], row["event_json"],
    )


def _store(db: _LearningEventsDb) -> PostgresLearningEventStore:
    return PostgresLearningEventStore(db.connect)


# --------------------------------------------------------------------------- #
# logical_key & backend resolution
# --------------------------------------------------------------------------- #

class TestLogicalKeyAndBackend:
    def test_quality_logical_key_matches_1115_non_outcome_rule(self):
        now = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        event = _quality_event("a-1", now)
        expected = canonical_integrity_checksum(
            {"tenant_id": TENANT, "kind": "historical_non_evidentiary", "entity_id": event.entity_id}
        )
        assert learning_event_logical_key(event) == expected

    def test_delayed_outcome_logical_key_matches_1115_outcome_rule(self):
        now = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        pred = _quality_event("a-1", now)
        outcome = _outcome_event(pred, "T+1", now + timedelta(days=2))
        expected = canonical_integrity_checksum({
            "tenant_id": TENANT,
            "prediction_id": "a-1",
            "horizon": "T+1",
            "contract_version": "delayed-outcome.v1",
            "market_data_variant": "as_first_known",
        })
        assert learning_event_logical_key(outcome) == expected

    @pytest.mark.parametrize(
        "env,expected",
        [
            ({}, "file"),
            ({"ANALYSIS_BACKEND": "sqlite"}, "file"),
            ({"ANALYSIS_BACKEND": "postgres"}, "postgres"),
            ({"TRUSTFORGE_LEARNING_EVENT_BACKEND": "postgres"}, "postgres"),
            ({"ANALYSIS_BACKEND": "postgres", "TRUSTFORGE_LEARNING_EVENT_BACKEND": "file"}, "file"),
            ({"ANALYSIS_BACKEND": "sqlite", "TRUSTFORGE_LEARNING_EVENT_BACKEND": " POSTGRES "}, "postgres"),
        ],
    )
    def test_resolve_backend(self, env, expected):
        assert resolve_learning_event_backend(env) == expected

    @pytest.mark.parametrize(
        "env",
        [
            {"TRUSTFORGE_LEARNING_EVENT_BACKEND": "mysql"},
            {"ANALYSIS_BACKEND": "postgress"},
        ],
    )
    def test_resolve_backend_rejects_typos_fail_closed(self, env):
        with pytest.raises(ValueError, match="unsupported"):
            resolve_learning_event_backend(env)


# --------------------------------------------------------------------------- #
# append / replay contract
# --------------------------------------------------------------------------- #

class TestPostgresLearningEventStore:
    def test_append_created_then_idempotent(self):
        db = _LearningEventsDb()
        store = _store(db)
        event = _quality_event("a-1", datetime(2026, 12, 11, 1, 0, tzinfo=UTC))

        assert store.append(event) == "created"
        assert store.append(event) == "idempotent"
        assert len(db.rows) == 1
        row = db.rows[event.identity]
        assert row["tenant_id"] == TENANT
        assert row["kind"] == "historical_non_evidentiary"
        assert row["entity_id"] == f"analysis-quality:a-1"
        assert row["revision"] == 1
        assert row["available_time"] == _parse(event.available_time)
        assert row["logical_key"] == learning_event_logical_key(event)
        assert serialize_learning_event(
            deserialize_learning_event(json.dumps(row["event_json"]))
        ) == serialize_learning_event(event)

    def test_append_same_identity_different_bytes_rejected(self):
        db = _LearningEventsDb()
        store = _store(db)
        now = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        original = _quality_event("a-1", now, question="原始問題")
        mutated = _quality_event("a-1", now, question="竄改問題")
        assert original.identity == mutated.identity

        assert store.append(original) == "created"
        with pytest.raises(LearningEventError, match="immutable"):
            store.append(mutated)
        assert len(db.rows) == 1

    def test_append_delayed_outcome_cross_identity_revision_fork_rejected(self):
        db = _LearningEventsDb()
        store = _store(db)
        now = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        pred = _quality_event("a-1", now)
        first = _outcome_event(pred, "T+1", now + timedelta(days=2))
        fork = replace(
            first,
            entity_id="delayed-outcome:forked",
            identity=canonical_identity(
                tenant_id=TENANT, kind="delayed_outcome",
                entity_id="delayed-outcome:forked", revision=1,
            ),
        )
        assert store.append(first) == "created"
        with pytest.raises(LearningEventError, match="logical revision conflict"):
            store.append(fork)
        assert len(db.rows) == 1

    def test_append_rejects_tampered_provenance_checksum_without_db_call(self):
        db = _LearningEventsDb()
        store = _store(db)
        event = _quality_event("a-1", datetime(2026, 12, 11, 1, 0, tzinfo=UTC))
        tampered_prov = dict(event.provenance)
        tampered_prov["checksum"] = "sha256:" + "0" * 64
        # Bypass __post_init__ to prove append() re-validates untrusted in-memory objects.
        tampered = object.__new__(LearningEvent)
        for field_name in (
            "schema_version", "kind", "tenant_id", "entity_id", "revision",
            "identity", "event_time", "available_time", "as_of_time", "payload",
        ):
            object.__setattr__(tampered, field_name, getattr(event, field_name))
        object.__setattr__(tampered, "provenance", tampered_prov)
        with pytest.raises(LearningEventError, match="checksum"):
            store.append(tampered)
        assert db.connect_calls == 0

    def test_append_enforces_size_limit(self):
        db = _LearningEventsDb()
        store = PostgresLearningEventStore(db.connect, maximum_event_bytes=64)
        with pytest.raises(LearningEventError, match="size limit"):
            store.append(_quality_event("a-1", datetime(2026, 12, 11, tzinfo=UTC)))
        assert db.connect_calls == 0

    def test_replay_orders_by_available_time_then_identity(self):
        db = _LearningEventsDb()
        store = _store(db)
        base = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        e_late = _quality_event("a-late", base + timedelta(hours=2))
        e_b = _quality_event("b-early", base)
        e_a = _quality_event("a-early", base)
        for event in (e_late, e_b, e_a):
            assert store.append(event) == "created"

        replayed = store.replay(trusted_tenant_id=TENANT)
        assert [e.identity for e in replayed] == [e_a.identity, e_b.identity, e_late.identity]

    def test_replay_enforces_tenant_isolation(self):
        db = _LearningEventsDb()
        store = _store(db)
        now = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        mine = _quality_event("mine", now, tenant_id=TENANT)
        theirs = _quality_event("theirs", now, tenant_id=OTHER_TENANT)
        store.append(mine)
        store.append(theirs)

        assert [e.identity for e in store.replay(trusted_tenant_id=TENANT)] == [mine.identity]
        assert [e.identity for e in store.replay(trusted_tenant_id=OTHER_TENANT)] == [theirs.identity]
        assert store.replay(trusted_tenant_id="unknown-tenant") == []

    @pytest.mark.parametrize("bad_tenant", ["", "   ", None, 123])
    def test_replay_rejects_blank_or_non_string_tenant(self, bad_tenant):
        db = _LearningEventsDb()
        with pytest.raises(LearningEventError, match="trusted_tenant_id is required"):
            _store(db).replay(trusted_tenant_id=bad_tenant)  # type: ignore[arg-type]
        assert db.connect_calls == 0

    def test_replay_rejects_cross_tenant_row_injection(self):
        db = _LearningEventsDb()
        store = _store(db)
        event = _quality_event("a-1", datetime(2026, 12, 11, 1, 0, tzinfo=UTC))
        store.append(event)
        # Simulate a corrupt/attack row whose column tenant differs from envelope.
        db.rows[event.identity]["tenant_id"] = OTHER_TENANT
        with pytest.raises(LearningEventError, match="envelope binding mismatch"):
            store.replay(trusted_tenant_id=OTHER_TENANT)

    @pytest.mark.parametrize(
        "corruption",
        [
            "checksum",
            "identity",
            "logical_key",
            "available_time",
            "non_canonical_time",
            "payload_question",
            "payload_decision_direction",
            "payload_decision_empty",
            "payload_failure_status",
            "payload_failure_code",
            "payload_failure_empty_code",
            "payload_evidence_snapshot",
            "payload_evidence_snapshot_id",
            "payload_mirror_analysis_id",
            "payload_pit_mirror",
        ],
    )
    def test_replay_rejects_tampered_rows(self, corruption):
        db = _LearningEventsDb()
        store = _store(db)
        now = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        event = _quality_event("a-1", now)
        partial_event = _quality_event("a-partial", now, partial=True)
        store.append(event)
        store.append(partial_event)
        row = db.rows[event.identity]
        partial_row = db.rows[partial_event.identity]
        if corruption == "checksum":
            row["event_json"]["provenance"]["checksum"] = "sha256:" + "f" * 64
        elif corruption == "identity":
            row["identity"] = "le1/trustforge/historical_non_evidentiary/forged/v1"
        elif corruption == "logical_key":
            row["logical_key"] = "sha256:" + "0" * 64
        elif corruption == "available_time":
            row["available_time"] = row["available_time"] + timedelta(seconds=1)
        elif corruption == "non_canonical_time":
            row["event_json"]["available_time"] = "2026-12-11T01:00:00+00:00"
        elif corruption == "payload_question":
            row["event_json"]["payload"]["question"] = "竄改後的問題"
        elif corruption == "payload_decision_direction":
            row["event_json"]["payload"]["decision"]["direction"] = ["bullish"]
        elif corruption == "payload_decision_empty":
            row["event_json"]["payload"]["decision"]["direction"] = "   "
        elif corruption == "payload_failure_status":
            row["event_json"]["payload"]["failure"]["status"] = "partial"
        elif corruption == "payload_failure_code":
            partial_row["event_json"]["payload"]["failure"]["failed_stage"] = "nonexistent_stage"
        elif corruption == "payload_failure_empty_code":
            partial_row["event_json"]["payload"]["failure"]["code"] = ""
        elif corruption == "payload_evidence_snapshot":
            row["event_json"]["payload"]["evidence_snapshot"][0]["trust"] = 0.99
        elif corruption == "payload_evidence_snapshot_id":
            row["event_json"]["payload"]["evidence_snapshot_id"] = "sha256:" + "0" * 64
        elif corruption == "payload_mirror_analysis_id":
            row["event_json"]["payload"]["analysis_id"] = "forged-analysis"
        else:
            row["event_json"]["provenance"]["source_record"]["pit"]["available_time"] = (
                "2026-12-11T01:00:01.000000Z"
            )
        with pytest.raises(LearningEventError):
            store.replay(trusted_tenant_id=TENANT)

    def test_append_conflict_reread_rejects_tampered_db_columns(self):
        db = _LearningEventsDb()
        store = _store(db)
        event = _quality_event("a-1", datetime(2026, 12, 11, 1, 0, tzinfo=UTC))
        assert store.append(event) == "created"
        row = db.rows[event.identity]

        row["tenant_id"] = OTHER_TENANT
        with pytest.raises(LearningEventError, match="envelope binding mismatch"):
            store.append(event)

        row["tenant_id"] = TENANT
        row["available_time"] = row["available_time"] + timedelta(seconds=1)
        with pytest.raises(LearningEventError, match="envelope binding mismatch"):
            store.append(event)

        row["available_time"] = _parse(event.available_time)
        row["logical_key"] = "sha256:" + "0" * 64
        with pytest.raises(LearningEventError, match="envelope binding mismatch"):
            store.append(event)

    def test_replay_applies_sql_limit_and_rejects_count_overflow(self):
        db = _LearningEventsDb()
        base = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        for index in range(3):
            _store(db).append(_quality_event(f"a-{index}", base + timedelta(minutes=index)))
        bounded = PostgresLearningEventStore(db.connect, maximum_event_count=2)
        with pytest.raises(LearningEventError, match="replay exceeds store limit"):
            bounded.replay(trusted_tenant_id=TENANT)
        replay_sql = next(s for s in db.sql_log if "ORDER BY available_time ASC" in s)
        assert "LIMIT %s" in replay_sql

        exact = PostgresLearningEventStore(db.connect, maximum_event_count=3)
        assert len(exact.replay(trusted_tenant_id=TENANT)) == 3

    def test_replay_enforces_per_event_byte_limit_before_decode(self):
        db = _LearningEventsDb()
        event = _quality_event("a-1", datetime(2026, 12, 11, 1, 0, tzinfo=UTC))
        _store(db).append(event)
        size = len(serialize_learning_event(event).encode("utf-8"))
        tight = PostgresLearningEventStore(db.connect, maximum_event_bytes=size - 1)
        with pytest.raises(LearningEventError, match="exceeds size limit"):
            tight.replay(trusted_tenant_id=TENANT)

    def test_append_large_float_jsonb_numeric_roundtrip_is_idempotent(self):
        db = _LearningEventsDb()
        store = _store(db)
        ts = _iso(datetime(2026, 12, 11, 1, 0, tzinfo=UTC))
        record = {"analysis_id": "a-big"}
        payload = {
            "diagnostic_id": "diag:big-float",
            "analysis_id": "a-big",
            "reason": "numeric",
            "notional": 1e20,
            "ratio": 0.30000000000000004,
            "one": 1.0,
        }
        event = make_learning_event(
            kind="candidate_diagnostic",
            tenant_id=TENANT,
            entity_id="diag:big-float",
            revision=1,
            event_time=ts,
            available_time=ts,
            as_of_time=ts,
            provenance={
                "source": "unit-test",
                "collector": "unit-test",
                "observed_at": ts,
                "tenant_id": TENANT,
                "version": "diag.v1",
                "source_record": record,
                "checksum": canonical_integrity_checksum(record),
            },
            payload=payload,
        )
        assert store.append(event) == "created"
        stored = db.rows[event.identity]["event_json"]
        # Real PG JSONB returns 1e20 as expanded integer 100000000000000000000.
        assert stored["payload"]["notional"] == 100000000000000000000
        assert type(stored["payload"]["notional"]) is int
        assert store.append(event) == "idempotent"

        for key, bad_value in (("notional", 2e20), ("one", True), ("ratio", "0.30000000000000004")):
            tampered = make_learning_event(
                kind="candidate_diagnostic",
                tenant_id=TENANT,
                entity_id="diag:big-float",
                revision=1,
                event_time=ts,
                available_time=ts,
                as_of_time=ts,
                provenance=event.provenance,
                payload={**payload, key: bad_value},
            )
            with pytest.raises(LearningEventError, match="immutable"):
                store.append(tampered)

    def test_cross_writer_outcome_key_rejects_missing_or_non_string_fields(self):
        now = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        pred = _quality_event("a-1", now)
        valid = _outcome_event(pred, "T+1", now + timedelta(days=2))
        db = _LearningEventsDb()
        outcome_store = PostgresDelayedOutcomeStore(db.connect)

        bad_payloads = []
        missing_cv = dict(valid.payload)
        missing_cv.pop("contract_version")
        bad_payloads.append(missing_cv)
        bad_payloads.append({**valid.payload, "contract_version": 1})
        bad_payloads.append({**valid.payload, "contract_version": "   "})
        bad_payloads.append({**valid.payload, "market_data_variant": None})
        bad_payloads.append({**valid.payload, "market_data_variant": 7})

        for payload in bad_payloads:
            candidate = make_learning_event(
                kind="delayed_outcome",
                tenant_id=valid.tenant_id,
                entity_id=valid.entity_id,
                revision=valid.revision,
                event_time=valid.event_time,
                available_time=valid.available_time,
                as_of_time=valid.as_of_time,
                provenance=valid.provenance,
                payload=payload,
            )
            with pytest.raises(LearningEventError, match="non-empty string"):
                learning_event_logical_key(candidate)
            with pytest.raises(LearningEventError, match="non-empty string"):
                outcome_store.append(candidate)
            with pytest.raises(LearningEventError, match="non-empty string"):
                _store(db).append(candidate)
        assert db.rows == {}

    def test_delayed_outcome_retry_with_new_labeled_at_converges_across_writers(self):
        db = _LearningEventsDb()
        now = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        pred = _quality_event("a-1", now)
        t1 = now + timedelta(days=2)
        first = _outcome_event(pred, "T+1", t1)
        retry = _outcome_event(pred, "T+1", t1 + timedelta(minutes=5), as_of=t1 + timedelta(minutes=10))
        assert first.identity == retry.identity
        assert serialize_learning_event(first) != serialize_learning_event(retry)

        # Cross-writer convergence: #1115 writes v1, #1114 retry converges to idempotent.
        assert PostgresDelayedOutcomeStore(db.connect).append(first) == "created"
        assert _store(db).append(retry) == "idempotent"
        assert len(db.rows) == 1

        # Semantic change under the same identity must still fail closed.
        changed_payload = {**retry.payload, "return_pct": 9.9}
        changed_record = {
            **dict(retry.provenance["source_record"]),
            "payload_checksum": canonical_integrity_checksum(changed_payload),
        }
        changed = make_learning_event(
            kind="delayed_outcome",
            tenant_id=retry.tenant_id,
            entity_id=retry.entity_id,
            revision=retry.revision,
            event_time=retry.event_time,
            available_time=retry.available_time,
            as_of_time=retry.as_of_time,
            provenance={
                **dict(retry.provenance),
                "source_record": changed_record,
                "checksum": canonical_integrity_checksum(changed_record),
            },
            payload=changed_payload,
        )
        with pytest.raises(LearningEventError, match="immutable"):
            _store(db).append(changed)

    @pytest.mark.parametrize("direction", ["hold", "long", "sell"])
    def test_builder_valid_non_enum_direction_roundtrip(self, direction):
        from trustforge.analysis_quality_event import build_analysis_quality_event

        db = _LearningEventsDb()
        store = _store(db)
        base = _quality_event("a-dir", datetime(2026, 12, 11, 1, 0, tzinfo=UTC))
        payload = json.loads(serialize_learning_event(base))["payload"]
        payload.pop("event_type")
        payload.pop("historical_answer_id")
        pit = {
            "event_time": base.event_time,
            "available_time": base.available_time,
            "as_of_time": base.as_of_time,
            "source_available_times": list(base.provenance["source_record"]["pit"]["source_available_times"]),
        }
        snapshot = {
            **payload,
            "tenant_id": TENANT,
            "event_time": base.event_time,
            "available_time": base.available_time,
            "as_of_time": base.as_of_time,
            "source_available_times": pit["source_available_times"],
            "provenance": {
                "source": "analysis-flow",
                "collector": "unit-test",
                "observed_at": base.available_time,
            },
            "decision": {"direction": direction, "state": "hold"},
        }
        event = build_analysis_quality_event(
            snapshot,
            trusted_tenant_id=TENANT,
            trusted_pit=pit,
            trusted_provenance=snapshot["provenance"],
        )
        assert store.append(event) == "created"
        assert store.append(event) == "idempotent"
        assert [e.identity for e in store.replay(trusted_tenant_id=TENANT)] == [event.identity]

    def test_builder_partial_summary_distinct_from_stage_detail_roundtrip(self):
        from trustforge.analysis_quality_event import build_analysis_quality_event

        db = _LearningEventsDb()
        store = _store(db)
        base = _quality_event("a-sum", datetime(2026, 12, 11, 1, 0, tzinfo=UTC))
        payload = json.loads(serialize_learning_event(base))["payload"]
        payload.pop("event_type")
        payload.pop("historical_answer_id")
        pit = {
            "event_time": base.event_time,
            "available_time": base.available_time,
            "as_of_time": base.as_of_time,
            "source_available_times": list(base.provenance["source_record"]["pit"]["source_available_times"]),
        }
        snapshot = {
            **payload,
            "tenant_id": TENANT,
            "event_time": base.event_time,
            "available_time": base.available_time,
            "as_of_time": base.as_of_time,
            "source_available_times": pit["source_available_times"],
            "provenance": {
                "source": "analysis-flow",
                "collector": "unit-test",
                "observed_at": base.available_time,
            },
            "quality": {**payload["quality"], "completeness": "incomplete"},
            "stage_metrics": [
                {
                    "stage": "retrieval",
                    "latency_ms": 500,
                    "status": "failed",
                    "attempts": 2,
                    "failure": {"code": "TimeoutError", "message": "provider timed out after 500ms"},
                }
            ],
            "failure": {
                "status": "partial",
                "failed_stage": "retrieval",
                "code": "PARTIAL",
                "message": "analysis partially completed",
                "retryable": True,
            },
        }
        event = build_analysis_quality_event(
            snapshot,
            trusted_tenant_id=TENANT,
            trusted_pit=pit,
            trusted_provenance=snapshot["provenance"],
        )
        assert store.append(event) == "created"
        assert store.append(event) == "idempotent"
        replayed = store.replay(trusted_tenant_id=TENANT)
        assert [e.identity for e in replayed] == [event.identity]
        assert replayed[0].payload["failure"]["code"] == "PARTIAL"
        assert replayed[0].payload["stage_metrics"][0]["failure"]["code"] == "TimeoutError"

    @pytest.mark.parametrize(
        "path,value",
        [
            (("evidence_stats", "evidence_count"), True),
            (("evidence_stats", "supporting_count"), -1),
            (("evidence_stats", "average_trust"), 99.0),
            (("confidence", "raw"), 5.0),
            (("confidence", "calibrated"), -1.0),
            (("quality", "missingness"), 42.0),
        ],
    )
    def test_replay_rejects_unhashed_numeric_field_tampering(self, path, value):
        db = _LearningEventsDb()
        store = _store(db)
        event = _quality_event("a-num", datetime(2026, 12, 11, 1, 0, tzinfo=UTC))
        store.append(event)
        # Tamper stored JSONB directly without recomputing any checksum.
        db.rows[event.identity]["event_json"]["payload"][path[0]][path[1]] = value
        with pytest.raises(LearningEventError):
            store.replay(trusted_tenant_id=TENANT)

    @pytest.mark.parametrize(
        "field,value",
        [("attempts", True), ("attempts", 0), ("latency_ms", -1), ("latency_ms", True)],
    )
    def test_replay_rejects_stage_metric_numeric_tampering(self, field, value):
        db = _LearningEventsDb()
        store = _store(db)
        event = _quality_event("a-stage", datetime(2026, 12, 11, 1, 0, tzinfo=UTC))
        store.append(event)
        db.rows[event.identity]["event_json"]["payload"]["stage_metrics"][0][field] = value
        with pytest.raises(LearningEventError):
            store.replay(trusted_tenant_id=TENANT)

    def test_delayed_outcome_non_mapping_source_record_fails_closed_without_attribute_error(self):
        db = _LearningEventsDb()
        store = _store(db)
        now = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        pred = _quality_event("a-1", now)
        t1 = now + timedelta(days=2)
        first = _outcome_event(pred, "T+1", t1)
        record = dict(first.provenance["source_record"])
        # learning_event_contract allows list source_record (frozen to tuple).
        list_record_prov = {
            **dict(first.provenance),
            "source_record": [record],
            "checksum": canonical_integrity_checksum([record]),
        }
        list_first = make_learning_event(
            kind="delayed_outcome",
            tenant_id=first.tenant_id,
            entity_id=first.entity_id,
            revision=first.revision,
            event_time=first.event_time,
            available_time=first.available_time,
            as_of_time=first.as_of_time,
            provenance=list_record_prov,
            payload=first.payload,
        )
        retry = _outcome_event(pred, "T+1", t1 + timedelta(minutes=5), as_of=t1 + timedelta(minutes=10))
        list_retry_prov = {
            **dict(retry.provenance),
            "source_record": [dict(retry.provenance["source_record"])],
            "checksum": canonical_integrity_checksum([dict(retry.provenance["source_record"])]),
        }
        list_retry = make_learning_event(
            kind="delayed_outcome",
            tenant_id=retry.tenant_id,
            entity_id=retry.entity_id,
            revision=retry.revision,
            event_time=retry.event_time,
            available_time=retry.available_time,
            as_of_time=retry.as_of_time,
            provenance=list_retry_prov,
            payload=retry.payload,
        )
        assert store.append(list_first) == "created"
        with pytest.raises(LearningEventError, match="immutable"):
            store.append(list_retry)
        with pytest.raises(LearningEventError):
            PostgresDelayedOutcomeStore(db.connect).append(list_retry)


class TestRunbookCommands:
    def test_gcloud_custom_delimiter_args_split_and_compile(self):
        runbook = (
            __import__("pathlib").Path(__file__).resolve().parents[1]
            / "docs" / "runbooks" / "THREE-TRACK-GCP-ENABLEMENT.md"
        ).read_text(encoding="utf-8")
        match = re.search(r'--args="(\^~\^[^\n"]+)"', runbook)
        assert match is not None, "runbook must use ^~^ custom delimiter for python -c args"
        raw = match.group(1)
        delimiter = raw[1]
        assert raw.startswith(f"^{delimiter}^") and raw.endswith('"') is False
        parts = raw[3:].split(delimiter)
        assert len(parts) == 2, f"expected ['-c', code], got {len(parts)} parts"
        assert parts[0] == "-c"
        compile(parts[1], "<runbook-reemit>", "exec")
        # Restore step must return to the formal 5-coin one-shot spec (no --coin).
        assert '--command="python" --args="scripts/run_analysis_flow.py"' in runbook

    @pytest.mark.parametrize("sqlstate", ["42P01", "42501"])
    def test_missing_table_and_permission_denied_fail_closed_sanitized(self, sqlstate, monkeypatch):
        secret = "super-secret-password"
        monkeypatch.setenv("TRUSTFORGE_DATABASE_HOST", "db.internal")
        monkeypatch.setenv("TRUSTFORGE_DATABASE_PASSWORD_FILE", f"/tmp/{secret}")
        db = _LearningEventsDb()
        if sqlstate == "42P01":
            db.missing_table = True
        else:
            db.deny_privilege = True
        store = _store(db)
        event = _quality_event("a-1", datetime(2026, 12, 11, 1, 0, tzinfo=UTC))

        for operation in (
            lambda: store.append(event),
            lambda: store.replay(trusted_tenant_id=TENANT),
        ):
            with pytest.raises(PostgresLearningEventStoreError) as exc_info:
                operation()
            assert exc_info.value.sqlstate == sqlstate
            assert sqlstate in str(exc_info.value)
            assert secret not in str(exc_info.value)
            assert exc_info.value.__cause__ is None

    def test_transient_sqlstate_classified_retryable(self):
        db = _LearningEventsDb()
        db.fail_with = _FakePgError("40P01", "deadlock detected: secret detail")
        with pytest.raises(PostgresLearningEventStoreTransientError) as exc_info:
            _store(db).replay(trusted_tenant_id=TENANT)
        assert exc_info.value.sqlstate == "40P01"
        assert "secret detail" not in str(exc_info.value)


# --------------------------------------------------------------------------- #
# _build_store selection & fail-soft pipeline behavior
# --------------------------------------------------------------------------- #

def _docs() -> list[Document]:
    now = datetime.now(UTC).timestamp()
    return [
        Document(id="a", kind="price", source="source-a",
                 text="BTC 價格盤整。", url="https://a.test", ts=now, meta={}),
        Document(id="b", kind="news", source="source-b",
                 text="BTC 市場成交量保持穩定。", url="https://b.test", ts=now, meta={}),
    ]


class TestBuildStoreSelection:
    def test_default_and_sqlite_select_file_store_unchanged(self, tmp_path, monkeypatch):
        monkeypatch.delenv(BACKEND_ENV, raising=False)
        monkeypatch.delenv("ANALYSIS_BACKEND", raising=False)
        flow = SimpleNamespace(path=tmp_path / "nested" / "flow.sqlite3")
        store = three_track_wiring._build_store(flow)
        assert isinstance(store, FileLearningEventStore)
        assert store.directory == tmp_path / "nested" / "learning_events"

        monkeypatch.setenv("ANALYSIS_BACKEND", "sqlite")
        assert isinstance(three_track_wiring._build_store(flow), FileLearningEventStore)

    def test_postgres_analysis_backend_selects_pg_without_touching_dummy_path(
        self, tmp_path, monkeypatch
    ):
        dummy = tmp_path / "does-not-exist" / "dummy.sqlite3"
        flow = SimpleNamespace(path=dummy)
        monkeypatch.delenv(BACKEND_ENV, raising=False)
        monkeypatch.setenv("ANALYSIS_BACKEND", "postgres")

        store = three_track_wiring._build_store(flow)
        assert isinstance(store, PostgresLearningEventStore)
        assert not dummy.exists()
        assert not (tmp_path / "does-not-exist").exists()

    def test_explicit_learning_backend_overrides_analysis_backend(self, tmp_path, monkeypatch):
        flow = SimpleNamespace(path=tmp_path / "dummy.sqlite3")
        monkeypatch.setenv("ANALYSIS_BACKEND", "sqlite")
        monkeypatch.setenv(BACKEND_ENV, "postgres")
        assert isinstance(three_track_wiring._build_store(flow), PostgresLearningEventStore)

        monkeypatch.setenv("ANALYSIS_BACKEND", "postgres")
        monkeypatch.setenv(BACKEND_ENV, "file")
        assert isinstance(three_track_wiring._build_store(flow), FileLearningEventStore)

    def test_unknown_backend_fails_closed_inside_emit_hooks(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *a, **kw: _docs())
        monkeypatch.setenv("TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED", "1")
        monkeypatch.delenv("ANALYSIS_BACKEND", raising=False)
        monkeypatch.setenv(BACKEND_ENV, "bogus")

        with caplog.at_level(logging.ERROR, logger="trustforge.three_track_wiring"):
            flow = AnalysisFlow(tmp_path / "flow.sqlite3")
            snapshot_id = flow.create_snapshot("BTC")
            jobs = flow.enqueue_matrix(snapshot_id)
            flow.start()
            flow.join()
            flow.stop()

        assert len(jobs) >= 1
        completed = flow._conn().execute(
            "SELECT count(*) FROM analysis_jobs WHERE state='completed'"
        ).fetchone()[0]
        assert completed == len(jobs)
        assert not (tmp_path / "learning_events").exists()
        errors = [r for r in caplog.records if r.name == "trustforge.three_track_wiring"]
        assert len(errors) == 1
        assert "fail-soft" in errors[0].getMessage()
        assert errors[0].exc_info is None
        assert "Traceback" not in caplog.text

    @pytest.mark.parametrize("failure_mode", ["missing_table", "unknown_backend", "missing_db_config"])
    def test_five_failed_jobs_log_once_sanitized_without_traceback(
        self, tmp_path, monkeypatch, caplog, failure_mode
    ):
        monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *a, **kw: _docs())
        monkeypatch.setenv("TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED", "1")
        monkeypatch.delenv("ANALYSIS_BACKEND", raising=False)
        if failure_mode == "missing_table":
            monkeypatch.setenv(BACKEND_ENV, "postgres")
            db = _LearningEventsDb()
            db.missing_table = True
            monkeypatch.setattr(
                PostgresLearningEventStore, "_open_connection", lambda self: db.connect()
            )
        elif failure_mode == "unknown_backend":
            monkeypatch.setenv(BACKEND_ENV, "bogus")
        else:
            monkeypatch.setenv(BACKEND_ENV, "postgres")
            monkeypatch.delenv("TRUSTFORGE_DATABASE_HOST", raising=False)
            monkeypatch.delenv("TRUSTFORGE_DATABASE_PASSWORD_FILE", raising=False)

        with caplog.at_level(logging.ERROR, logger="trustforge.three_track_wiring"):
            flow = AnalysisFlow(tmp_path / "flow.sqlite3")
            snapshot_id = flow.create_snapshot("BTC")
            jobs = flow.enqueue_matrix(snapshot_id)
            flow.start()
            flow.join()
            flow.stop()

        assert len(jobs) == 5
        completed = flow._conn().execute(
            "SELECT count(*) FROM analysis_jobs WHERE state='completed'"
        ).fetchone()[0]
        assert completed == 5
        errors = [r for r in caplog.records if r.name == "trustforge.three_track_wiring"]
        assert len(errors) == 1, caplog.text
        assert errors[0].exc_info is None
        assert "Traceback" not in caplog.text
        assert "fail-soft" in errors[0].getMessage()
        if failure_mode == "missing_table":
            assert "42P01" in errors[0].getMessage()

    @pytest.mark.parametrize("sqlstate", ["42P01", "42501"])
    def test_pg_outage_does_not_break_real_analysis_pipeline(
        self, tmp_path, monkeypatch, caplog, sqlstate
    ):
        monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *a, **kw: _docs())
        monkeypatch.setenv("TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED", "1")
        monkeypatch.delenv("ANALYSIS_BACKEND", raising=False)
        monkeypatch.setenv(BACKEND_ENV, "postgres")
        db = _LearningEventsDb()
        if sqlstate == "42P01":
            db.missing_table = True
        else:
            db.deny_privilege = True
        monkeypatch.setattr(PostgresLearningEventStore, "_connect", None, raising=False)
        monkeypatch.setattr(
            PostgresLearningEventStore, "_open_connection", lambda self: db.connect()
        )

        with caplog.at_level(logging.ERROR, logger="trustforge.three_track_wiring"):
            flow = AnalysisFlow(tmp_path / "flow.sqlite3")
            snapshot_id = flow.create_snapshot("BTC")
            jobs = flow.enqueue_matrix(snapshot_id)
            flow.start()
            flow.join()
            flow.stop()

        completed = flow._conn().execute(
            "SELECT count(*) FROM analysis_jobs WHERE state='completed'"
        ).fetchone()[0]
        assert completed == len(jobs)
        assert three_track_wiring.emit_for_completed_job(flow, jobs[0]) is None
        assert not (tmp_path / "learning_events").exists()
        assert "fail-soft" in caplog.text
        assert sqlstate in caplog.text

    def test_completed_job_writes_to_pg_and_is_idempotent(self, tmp_path, monkeypatch):
        monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *a, **kw: _docs())
        monkeypatch.setenv("TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED", "1")
        monkeypatch.setenv("ANALYSIS_BACKEND", "sqlite")
        monkeypatch.setenv(BACKEND_ENV, "postgres")
        db = _LearningEventsDb()
        monkeypatch.setattr(
            PostgresLearningEventStore, "_open_connection", lambda self: db.connect()
        )

        flow = AnalysisFlow(tmp_path / "flow.sqlite3")
        snapshot_id = flow.create_snapshot("BTC")
        jobs = flow.enqueue_matrix(snapshot_id)
        flow.start()
        flow.join()
        flow.stop()

        # Pipeline already emitted once per job via PG store; zero local files.
        assert not (tmp_path / "learning_events").exists()
        events = _store(db).replay(trusted_tenant_id=TENANT)
        assert len(events) == len(jobs)
        assert all(e.payload["event_type"] == "analysis-quality.v1" for e in events)

        again = three_track_wiring.emit_for_completed_job(flow, jobs[0])
        assert again is not None
        assert len(db.rows) == len(jobs)


# --------------------------------------------------------------------------- #
# End-to-end contract with #1115 PostgresDelayedOutcomeStore.list_predictions
# --------------------------------------------------------------------------- #

class TestDelayedOutcomeContract:
    def test_written_quality_event_satisfies_1115_candidate_predicates(self):
        """Verify #1115 candidate CTE predicates against stored quality events."""

        db = _LearningEventsDb()
        store = _store(db)
        base = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        complete = _quality_event("done-1", base)
        partial = _quality_event("failed-1", base, partial=True)
        store.append(complete)
        store.append(partial)

        # Exercise the exact candidate predicate used by #1115 _candidate_cte.
        due_sql = (
            "WITH req AS (SELECT unnest(%s::text[]) AS horizon), "
            "candidates AS (SELECT p.identity, p.available_time, p.event_json, "
            "(SELECT COUNT(*) FROM req r WHERE FALSE) AS terminal_count, "
            "p.available_time + INTERVAL '1 day' AS next_due_at, "
            "TRUE AS has_fresh_due FROM trustforge.learning_events AS p "
            "WHERE p.kind = 'historical_non_evidentiary' "
            "AND p.tenant_id = %s AND p.available_time <= %s "
            "AND p.event_json->'payload'->>'event_type' = 'analysis-quality.v1') "
            "SELECT event_json FROM candidates WHERE terminal_count < %s AND next_due_at <= %s "
            "ORDER BY has_fresh_due DESC, next_due_at ASC, available_time ASC, identity ASC LIMIT %s"
        )
        cutoff = _iso(base + timedelta(days=1))
        rows = db.select_predictions_cte(
            due_sql, (["T+1", "T+7", "T+14"], TENANT, cutoff, 3, cutoff, 10)
        )
        found = [deserialize_learning_event(json.dumps(r[0])) for r in rows]
        assert [e.identity for e in found] == [complete.identity]
        assert found[0].payload["analysis_id"] == "done-1"
        assert found[0].available_time == complete.available_time

    def test_written_quality_event_is_read_by_real_1115_list_predictions(self, tmp_path, monkeypatch):
        from trustforge import delayed_outcome_runner as runner_mod

        monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *a, **kw: _docs())
        monkeypatch.setenv("TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED", "1")
        monkeypatch.setenv(BACKEND_ENV, "postgres")
        db = _LearningEventsDb()
        monkeypatch.setattr(
            PostgresLearningEventStore, "_open_connection", lambda self: db.connect()
        )

        flow = AnalysisFlow(tmp_path / "flow.sqlite3")
        snapshot_id = flow.create_snapshot("BTC")
        jobs = flow.enqueue_matrix(snapshot_id)
        flow.start()
        flow.join()
        flow.stop()

        predictions = _store(db).replay(trusted_tenant_id=TENANT)
        assert predictions
        target = predictions[0]
        # Also emit a failed/partial job event: must NOT be picked up as a prediction.
        failed_event = _quality_event(
            "failed-job", _parse(target.available_time), partial=True
        )
        _store(db).append(failed_event)

        outcome_store = PostgresDelayedOutcomeStore(db.connect)
        as_of = _parse(target.available_time) + timedelta(days=2)
        listed = outcome_store.list_predictions(tenant_id=TENANT, as_of=as_of, limit=50)
        listed_ids = {e.identity for e in listed}
        assert target.identity in listed_ids
        assert failed_event.identity not in listed_ids
        assert {e.payload["analysis_id"] for e in listed} == {
            e.payload["analysis_id"] for e in predictions
        }

        # Once all three horizons reach a terminal labeled outcome (#1115),
        # the prediction leaves the due/revision candidate set.
        for horizon in ("T+1", "T+7", "T+14"):
            outcome = _outcome_event(target, horizon, as_of)
            assert outcome_store.append(outcome) in {"created", "idempotent"}
        remaining = outcome_store.list_predictions(tenant_id=TENANT, as_of=as_of, limit=50)
        assert target.identity not in {e.identity for e in remaining}
        assert runner_mod.is_complete_analysis_event(target) is True
