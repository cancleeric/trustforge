"""R3 regression tests for delayed_outcome_pg EDF scheduling and invariants (#1115)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Mapping

import pytest

from tests.test_delayed_outcome_runner import (
    CONTRACT_VERSION,
    ROOT,
    UTC,
    DelayedOutcomeRunner,
    InMemoryAuthority,
    InMemoryOutcomeStore,
    RetryPolicy,
    RunnerConfig,
    _analysis,
    _FakeCursor,
    _HybridPgStore,
    _iso,
    _price,
    _runner,
    _StatefulPgTable,
    _ts,
    _utc_calendar,
    _xnys_calendar,
)
from trustforge.delayed_outcome_labeler import validate_canonical_delayed_outcome
from trustforge.delayed_outcome_pg import (
    PostgresDelayedOutcomeStore,
    _bucket_query,
    _due_query,
    _translate_store_exception,
)
from trustforge.delayed_outcome_runner import (
    DelayedOutcomeRunnerError,
    TransientStoreError,
    is_complete_analysis_event,
    is_transient_error,
    logical_outcome_key,
)
from trustforge.learning_event_contract import (
    LearningEvent,
    LearningEventError,
    canonical_integrity_checksum,
    deserialize_learning_event,
    make_learning_event,
    serialize_learning_event,
)
from trustforge.delayed_outcome_runner import CalendarSession, VenueCalendar


def _fast_analysis(analysis_id: str, available: datetime, *, coin: str = "BTC") -> LearningEvent:
    ts = _iso(available)
    return make_learning_event(
        kind="historical_non_evidentiary",
        tenant_id="trustforge",
        entity_id=f"analysis-quality:{analysis_id}",
        revision=1,
        event_time=ts,
        available_time=ts,
        as_of_time=ts,
        provenance={
            "source": "analysis-flow", "collector": "unit-test", "observed_at": ts,
            "tenant_id": "trustforge", "version": "analysis-quality.v1",
            "source_record": {"analysis_id": analysis_id},
            "checksum": canonical_integrity_checksum({"analysis_id": analysis_id}),
        },
        payload={
            "event_type": "analysis-quality.v1",
            "historical_answer_id": f"ans-{analysis_id}",
            "question": "Will it rise?",
            "analysis_id": analysis_id,
            "coin": coin,
            "decision": {"direction": "bullish", "state": "buy"},
            "failure": {"status": "complete"},
        },
    )


def _bind_cte_params(sql: str, params: tuple) -> dict:
    """Bind ``%s`` placeholders strictly by SQL context, type, and semantics."""

    parts = sql.split("%s")
    assert len(parts) - 1 == len(params), (
        f"placeholder/param arity mismatch: {len(parts) - 1} vs {len(params)}"
    )
    bound: dict[str, object] = {}
    timestamps: list[datetime] = []
    for i, value in enumerate(params):
        tail = parts[i][-80:]
        head = parts[i + 1][:40]
        if "unnest(" in tail:
            assert isinstance(value, list) and all(isinstance(v, str) for v in value)
            bound["horizons"] = tuple(value)
        elif "p.tenant_id = " in tail:
            assert isinstance(value, str) and value
            bound["tenant"] = value
        elif any(
            token in tail
            for token in (
                "p.available_time <= ", "p.available_time >= ",
                "next_due_at <= ", "next_due_at > ",
            )
        ):
            assert isinstance(value, str) and value.endswith("Z"), (
                f"placeholder #{i} expected ISO UTC string, got {type(value).__name__}: {value!r}"
            )
            following_sql = parts[i + 1] + (parts[i + 2] if i + 2 < len(parts) else "")
            if re.match(r"^(?:::timestamptz)?\s*[-+]\s*\(", head) and "INTERVAL" in following_sql:
                # psycopg sends str as `unknown`; without an explicit cast PG
                # resolves `unknown - interval` to `interval - interval` (42883).
                assert head.startswith("::timestamptz"), (
                    f"placeholder #{i} in interval arithmetic requires ::timestamptz cast: {head!r}"
                )
            parsed = _ts(value)
            timestamps.append(parsed)
            if "p.available_time <= " in tail:
                bound["as_of"] = parsed
            elif "p.available_time >= " in tail:
                bound["window_start"] = parsed
            else:
                bound["due_cutoff"] = parsed
        elif "* INTERVAL '1 day')" in head:
            assert type(value) is int and value > 0
            bound["window_days"] = value
        elif "BIT(28)::INT, " in tail:
            assert type(value) is int and value > 0
            bound["buckets"] = value
        elif "MOD(" in parts[max(0, i - 1)] and tail.strip() == ") =":
            assert type(value) is int and value >= 0
            bound["bucket_idx"] = value
        elif "terminal_count < " in tail:
            assert type(value) is int and value > 0
            bound["req_count"] = value
        elif "LIMIT " in tail:
            assert type(value) is int and value > 0
            bound["limit"] = value
        elif "OFFSET " in tail:
            assert type(value) is int and value >= 0
            bound["offset"] = value
        elif "market_data_variant' = " in tail or " = 'as_first_known'" in head:
            assert value in {"as_first_known", "latest_official"}
            bound["variant"] = value
        elif "contract_version' = " in tail:
            assert value == CONTRACT_VERSION
            bound["contract"] = value
        else:
            raise AssertionError(f"unclassified placeholder #{i}: ...{tail!r} %s {head!r}...")
    assert len(set(timestamps)) == 1, f"inconsistent as_of bindings: {timestamps}"
    if "bucket_idx" in bound:
        assert bound["buckets"] > 0  # never MOD(..., 0)
        assert bound["window_start"] == bound["as_of"]
        bound["window_cutoff"] = bound["as_of"] - timedelta(days=bound["window_days"])
        expected_bucket = int(bound["as_of"].timestamp() // 3600) % bound["buckets"]
        assert bound["bucket_idx"] == expected_bucket
    return bound


class _SimulatedPgStore(PostgresDelayedOutcomeStore):
    """Executes real SQL queries via context-bound params against in-memory rows."""

    def __init__(self, predictions: list[LearningEvent], **kwargs):
        self._preds = list(predictions)
        self._outcomes: dict[str, LearningEvent] = {}
        self._by_key: dict[str, list[LearningEvent]] = {}
        self._by_source: dict[tuple, list[LearningEvent]] = {}
        self.last_listed_ids: list[str] = []
        super().__init__(self._connect_sim, **kwargs)

    def add_predictions(self, events: list[LearningEvent]) -> None:
        self._preds.extend(events)

    def list_predictions(self, **kwargs):
        events = super().list_predictions(**kwargs)
        self.last_listed_ids = [ev.payload["analysis_id"] for ev in events]
        return events

    def _index_outcome(self, ev: LearningEvent) -> None:
        key = logical_outcome_key(
            tenant_id=ev.tenant_id, analysis_id=ev.payload["analysis_id"],
            horizon=ev.payload["horizon"], contract_version=ev.payload["contract_version"],
            market_data_variant=ev.payload["market_data_variant"],
        )
        self._by_key.setdefault(key, []).append(ev)
        src_key = (
            ev.tenant_id, ev.payload.get("source_event_identity"),
            ev.payload.get("market_data_variant"), ev.payload.get("contract_version"),
            ev.payload.get("horizon"),
        )
        self._by_source.setdefault(src_key, []).append(ev)

    @staticmethod
    def _is_terminal_row(ev: LearningEvent, variant: str) -> bool:
        maturity = ev.payload.get("maturity")
        reason = ev.payload.get("reason_code")
        if maturity == "labeled":
            return variant == "as_first_known"
        if maturity == "unavailable" and reason != "CALENDAR_GAP":
            return variant == "as_first_known" or reason != "LATE_AFTER_CUTOFF"
        return False

    def _connect_sim(self):
        store = self

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                if sql.startswith("WITH req AS"):
                    q = _bind_cte_params(sql, tuple(params))
                    horizons = q["horizons"]
                    variant = q["variant"]
                    contract = q["contract"]
                    tenant = q["tenant"]
                    as_of = q["as_of"]
                    bucket_mode = "bucket_idx" in q
                    req_count = q["req_count"]
                    due_cutoff = q["due_cutoff"]
                    matched = []
                    for p in store._preds:
                        if p.tenant_id != tenant or _ts(p.available_time) > as_of:
                            continue
                        failure = p.payload.get("failure")
                        if failure is not None and (
                            not isinstance(failure, Mapping)
                            or failure.get("status", "complete") != "complete"
                        ):
                            continue
                        if bucket_mode and (
                            _ts(p.available_time) < q["window_cutoff"]
                            or int(hashlib.md5(p.identity.encode()).hexdigest()[:7], 16)
                            % q["buckets"] != q["bucket_idx"]
                        ):
                            continue
                        terminal_count = 0
                        dues = []
                        has_fresh_due = False
                        for idx, h in enumerate(horizons):
                            related = store._by_source.get(
                                (tenant, p.identity, variant, contract, h), ()
                            )
                            if any(store._is_terminal_row(o, variant) for o in related):
                                terminal_count += 1
                            latest = max(related, key=lambda o: o.revision) if related else None
                            if latest is None or latest.payload.get("maturity") == "pending":
                                has_fresh_due = True
                                dues.append(_ts(p.available_time) + timedelta(days=(1, 7, 14)[idx]))
                            elif (
                                latest.payload.get("maturity") == "unavailable"
                                and latest.payload.get("reason_code") in {"LATE_AFTER_CUTOFF", "CALENDAR_GAP"}
                            ):
                                dues.append(_ts(latest.available_time) + timedelta(hours=1))
                        if terminal_count >= req_count:
                            continue
                        next_due = min(dues) if dues else None
                        if bucket_mode:
                            if next_due is None or next_due > due_cutoff:
                                matched.append((not has_fresh_due, next_due, p.available_time, p.identity, p))
                        elif next_due is not None and next_due <= due_cutoff:
                            matched.append((not has_fresh_due, next_due, p.available_time, p.identity, p))
                    matched.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
                    if bucket_mode and "OFFSET %s" in sql:
                        offset, limit = q["offset"], q["limit"]
                        chosen = [m[4] for m in matched[offset : offset + limit]]
                    elif bucket_mode and "SELECT COUNT(*)" in sql:
                        return _FakeCursor(row=(len(matched),))
                    else:
                        chosen = [m[4] for m in matched[: q["limit"]]]
                    return _FakeCursor(rows=[(serialize_learning_event(ev),) for ev in chosen])
                if sql.startswith("INSERT INTO trustforge.learning_events"):
                    identity = params[0]
                    if identity in store._outcomes:
                        return _FakeCursor(rowcount=0)
                    ev = deserialize_learning_event(params[7])
                    store._outcomes[identity] = ev
                    store._index_outcome(ev)
                    return _FakeCursor(rowcount=1)
                if "WHERE identity = %s" in sql:
                    ev = store._outcomes.get(params[0])
                    return _FakeCursor(row=(serialize_learning_event(ev),) if ev else None)
                if "WHERE logical_key = %s AND revision = %s" in sql:
                    ev = next(
                        (o for o in store._by_key.get(params[0], ()) if o.revision == params[1]),
                        None,
                    )
                    return _FakeCursor(row=(serialize_learning_event(ev),) if ev else None)
                if "ORDER BY revision DESC LIMIT 1" in sql:
                    matches = sorted(
                        store._by_key.get(params[0], ()), key=lambda o: o.revision, reverse=True
                    )
                    return _FakeCursor(row=(serialize_learning_event(matches[0]),) if matches else None)
                raise AssertionError(sql)

        return _Conn()


def test_edf_steady_state_high_arrival_rate_closes_t1_t7_t14_without_starvation():
    calendar = _utc_calendar(days=40)
    base = _ts("2026-07-01T00:00:00Z")
    prices = [
        _price(
            calendar, (base + timedelta(days=d)).date().isoformat(),
            f"{100 + d}.00000000", _iso(base + timedelta(days=d + 1, minutes=10)),
        )
        for d in range(39)
    ]
    authority = InMemoryAuthority({"BTC": calendar}, prices)
    store = _SimulatedPgStore([], revision_buckets=24)
    runner = DelayedOutcomeRunner(
        store=store, authority=authority, config=RunnerConfig(default_limit=50),
        retry_policy=RetryPolicy(jitter_ratio=0), sleep=lambda _s: None,
    )
    first_hour_ids = {f"h00-{i:02d}" for i in range(20)}
    for hour in range(0, 24 * 18):
        now = base + timedelta(hours=hour)
        store.add_predictions([_fast_analysis(f"h{hour:02d}-{i:02d}", now) for i in range(20)])
        if hour < 25:
            continue
        summary = runner.run(as_of=now, horizons=("T+1", "T+7", "T+14"))
        assert summary["failed"] == 0, summary["errors"]
        if hour == 50:
            t1_done = [
                o for o in store._outcomes.values()
                if o.payload["analysis_id"] in first_hour_ids and o.payload["horizon"] == "T+1"
            ]
            assert len(t1_done) == 20  # hour-0 T+1 (matures hour 49) closed on schedule

    for aid in first_hour_ids:
        closed_horizons = {
            o.payload["horizon"]
            for o in store._outcomes.values()
            if o.payload["analysis_id"] == aid and o.payload["maturity"] == "labeled"
        }
        assert closed_horizons == {"T+1", "T+7", "T+14"}


def test_as_first_known_calendar_gap_recovers_after_repair():
    base = _xnys_calendar()
    gap_calendar = replace(
        base,
        sessions=tuple(
            CalendarSession("2026-07-05", "unknown", None) if s.label == "2026-07-05" else s
            for s in base.sessions
        ),
    )
    analysis = _analysis(available="2026-07-02T19:00:00Z")
    prices_gap = [_price(gap_calendar, "2026-07-02", "100.00000000", "2026-07-02T21:00:00Z")]
    store = InMemoryOutcomeStore([analysis])
    _runner(store, InMemoryAuthority({"XYZ": gap_calendar}, prices_gap)).run(
        as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1", "T+7")
    )
    _runner(store, InMemoryAuthority({"XYZ": gap_calendar}, prices_gap)).run(
        as_of=_ts("2026-07-10T12:00:00Z"), horizons=("T+1", "T+7")
    )
    gap_v1 = next(o for o in store.events.values() if o.payload["horizon"] == "T+7")
    assert gap_v1.payload["maturity"] == "unavailable"
    assert gap_v1.payload["reason_code"] == "CALENDAR_GAP"

    repaired_prices = [
        _price(base, "2026-07-02", "100.00000000", "2026-07-02T21:00:00Z"),
        _price(base, "2026-07-14", "110.00000000", "2026-07-14T21:00:00Z"),
    ]
    recovered = _runner(store, InMemoryAuthority({"XYZ": base}, repaired_prices)).run(
        as_of=_ts("2026-07-15T00:00:00Z"), horizons=("T+1", "T+7")
    )
    assert recovered["failed"] == 0
    assert recovered["superseded"] == 1
    v2 = max(
        (o for o in store.events.values() if o.payload["horizon"] == "T+7"),
        key=lambda o: o.revision,
    )
    assert v2.revision == 2
    assert v2.payload["maturity"] == "labeled"
    assert v2.payload["supersedes_outcome_id"] == gap_v1.payload["outcome_id"]


def test_latest_official_accepts_post_cutoff_official_revision_of_labeled():
    calendar = _xnys_calendar()
    analysis = _analysis()
    start = _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z")
    target = _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z")
    retro = _price(calendar, "2026-07-02", "120.00000000", "2026-07-10T00:00:00Z")
    authority = InMemoryAuthority({"XYZ": calendar}, [start, target])
    store = InMemoryOutcomeStore([analysis])
    runner = _runner(store, authority, variant="latest_official")
    runner.run(as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",))
    authority.prices.append(retro)
    revised = runner.run(as_of=_ts("2026-07-10T01:00:00Z"), horizons=("T+1",))
    assert revised["failed"] == 0
    assert revised["superseded"] == 1
    v2 = max(store.events.values(), key=lambda o: o.revision)
    assert v2.revision == 2
    assert v2.payload["maturity"] == "labeled"
    assert v2.payload["reason_code"] == "LATE_AFTER_CUTOFF"
    assert v2.payload["return_pct"] == "20.00000000"

    orphan = _runner(
        InMemoryOutcomeStore([analysis]), InMemoryAuthority({"XYZ": calendar}, [start, retro])
    )
    assert orphan.run(as_of=_ts("2026-07-10T01:00:00Z"), horizons=("T+1",))["failed"] == 1


def test_latest_official_bucket_rotation_covers_labeled_predictions_beyond_limit():
    calendar = _utc_calendar(days=10)
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-02T00:10:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-03T00:10:00Z"),
    ]
    authority = InMemoryAuthority({"BTC": calendar}, prices)
    preds = [_fast_analysis(f"old-{i:02d}", _ts("2026-07-01T12:00:00Z")) for i in range(60)]
    store = _SimulatedPgStore(preds, revision_buckets=4, revision_window_days=45)
    for ev in preds:
        DelayedOutcomeRunner(
            store=store, authority=authority,
            config=RunnerConfig(market_data_variant="latest_official"),
        )._observe_one(ev, horizon="T+1", as_of=_ts("2026-07-03T01:00:00Z"), dry_run=False)
    runner = DelayedOutcomeRunner(
        store=store, authority=authority,
        config=RunnerConfig(default_limit=10, market_data_variant="latest_official"),
    )
    covered_ids: set[str] = set()
    for hour in range(12):  # three rotations: largest bucket has 26 > 2*limit items
        summary = runner.run(
            as_of=_ts("2026-07-03T04:00:00Z") + timedelta(hours=hour), horizons=("T+1",)
        )
        assert summary["failed"] == 0
        assert 1 <= summary["predictions_scanned"] <= 10
        assert summary["idempotent"] == summary["predictions_scanned"]
        covered_ids.update(store.last_listed_ids)
    assert len(covered_ids) == 60  # all 60 labeled predictions covered within three rotations


def test_non_mapping_failure_payload_is_skipped_in_sql_and_python():
    base = _fast_analysis("an-ok", _ts("2026-07-01T19:00:00Z"), coin="XYZ")
    bad_events = [
        replace(
            _fast_analysis(f"bad-{i}", _ts("2026-07-01T19:00:00Z"), coin="XYZ"),
            payload={
                **_fast_analysis(f"bad-{i}", _ts("2026-07-01T19:00:00Z"), coin="XYZ").payload,
                "failure": bad,
            },
        )
        for i, bad in enumerate(("failed", ["x"], 42))
    ]
    none_base = _fast_analysis("none", _ts("2026-07-01T19:00:00Z"), coin="XYZ")
    none_failure = replace(none_base, payload={**none_base.payload, "failure": None})
    assert not any(is_complete_analysis_event(ev) for ev in bad_events)
    assert is_complete_analysis_event(none_failure)
    store = _SimulatedPgStore([*bad_events, none_failure])
    summary = DelayedOutcomeRunner(
        store=store, authority=InMemoryAuthority({"XYZ": _xnys_calendar()})
    ).run(as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",))
    assert summary["failed"] == 0
    assert summary["predictions_scanned"] == 1


def test_psycopg_permanent_operational_errors_not_retried():
    OperationalError = type("OperationalError", (Exception,), {"__module__": "psycopg"})
    InvalidPassword = type(
        "InvalidPassword", (OperationalError,), {"__module__": "psycopg.errors", "sqlstate": "28P01"}
    )
    DiskFull = type(
        "DiskFull", (OperationalError,), {"__module__": "psycopg.errors", "sqlstate": "53100"}
    )
    assert not is_transient_error(InvalidPassword("bad password"))
    assert not is_transient_error(DiskFull("disk full"))
    pw_err = _translate_store_exception(InvalidPassword("bad password"))
    assert pw_err.code == "store_unconfigured" and not pw_err.retryable
    disk_err = _translate_store_exception(DiskFull("disk full"))
    assert disk_err.code == "store_error" and not disk_err.retryable
    conn_err = type(
        "OperationalError", (Exception,), {"__module__": "psycopg", "sqlstate": "08006"}
    )("reset")
    assert is_transient_error(conn_err)


def test_convergence_rejects_corrupt_timeline_and_stale_as_of_converges():
    from trustforge.delayed_outcome_pg import _semantically_equivalent_outcome

    calendar = _xnys_calendar()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
    ]
    authority = InMemoryAuthority({"XYZ": calendar}, prices)
    analysis = _analysis()
    table = _StatefulPgTable()
    _runner(_HybridPgStore(table.connect, [analysis]), authority, variant="latest_official").run(
        as_of=_ts("2026-07-03T01:00:00Z"), horizons=("T+1",)
    )
    winner = _HybridPgStore(table.connect, [analysis]).current_outcome(
        tenant_id="trustforge", analysis_id="an-1", horizon="T+1",
        contract_version=CONTRACT_VERSION, market_data_variant="latest_official",
    )
    corrupt = replace(winner, available_time="2026-07-02T12:00:00Z")
    assert not _semantically_equivalent_outcome(corrupt, winner)

    summary = _runner(
        _HybridPgStore(table.connect, [analysis]), authority, variant="latest_official"
    ).run(as_of=_ts("2026-07-03T00:30:00Z"), horizons=("T+1",))
    assert summary["failed"] == 0
    assert summary["idempotent"] == 1


def test_authority_timeout_contract_and_validation_cache():
    calendar = _xnys_calendar()
    analysis = _analysis()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
    ]
    clock = {"t": 0.0}
    slow = InMemoryAuthority({"XYZ": calendar}, prices)

    def slow_calendar(instrument: str, *, as_of: datetime):
        clock["t"] += 16.0
        return calendar

    slow.calendar_for = slow_calendar  # type: ignore[method-assign]
    store = InMemoryOutcomeStore([analysis])
    summary = DelayedOutcomeRunner(
        store=store, authority=slow, monotonic=lambda: clock["t"],
        retry_policy=RetryPolicy(max_attempts=1, jitter_ratio=0), sleep=lambda _s: None,
    ).run(as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",))
    assert summary["failed"] == 1
    assert store.append_calls == 0

    fast = InMemoryAuthority({"XYZ": calendar}, prices)
    second = _analysis(analysis_id="an-2")
    batch_store = InMemoryOutcomeStore([analysis, second])
    _runner(batch_store, fast).run(as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",))
    events = list(batch_store.events.values())
    assert len(events) == 2
    fast.calendar_calls = 0
    fast.price_calls = 0
    cache: dict = {}
    for ev in events:
        validate_canonical_delayed_outcome(
            ev, source_analysis=analysis if ev.payload["analysis_id"] == "an-1" else second,
            trusted_market_data_authority=fast, authority_cache=cache,
        )
    assert fast.calendar_calls == 1
    assert fast.price_calls == 1


def test_r3_sql_and_runbook_contracts():
    base = ROOT / "docs" / "db-steps" / "gcp-learning-events"
    migration = (base / "migration.sql").read_text(encoding="utf-8")
    assert "(event_json->>'available_time')::timestamptz = available_time" in migration
    assert "ALTER FUNCTION trustforge.reject_learning_event_mutation() OWNER TO trustforge_owner_role" in migration
    assert "idx_learning_events_outcome_source" in migration
    assert "source_event_identity" in migration and "contract_version" in migration
    data_check = (base / "data-check.sql").read_text(encoding="utf-8")
    assert "pg_auth_members" in data_check
    runbook = (ROOT / "docs" / "runbooks" / "DELAYED-OUTCOMES-GCP-JOB.md").read_text(encoding="utf-8")
    assert '--set-secrets="/var/run/' not in runbook
    assert "TRUSTFORGE_DB_PASSWORD=trustforge_app:latest" in runbook
    assert "hAuth" in runbook


def test_bucket_query_sql_contract_and_midnight_bucket_zero():
    # 2026-07-04T00:00:00Z has hour-of-day 0 -> bucket_index == 0 (MOD divisor > 0).
    midnight = _ts("2026-07-04T00:00:00Z")
    assert int(midnight.timestamp() // 3600) % 24 == 0
    for sql, params in (
        _due_query(
            tenant_id="trustforge", as_of=midnight, limit=50,
            horizons=("T+1", "T+7", "T+14"), market_data_variant="latest_official",
        ),
        _bucket_query(
            tenant_id="trustforge", as_of=midnight, horizons=("T+1", "T+7", "T+14"),
            market_data_variant="latest_official", revision_window_days=45,
            revision_buckets=24, count_only=True,
        ),
        _bucket_query(
            tenant_id="trustforge", as_of=midnight, horizons=("T+1", "T+7", "T+14"),
            market_data_variant="latest_official", revision_window_days=45,
            revision_buckets=24, count_only=False, limit=7, offset=3,
        ),
    ):
        bound = _bind_cte_params(sql, params)
        if "bucket_idx" in bound:
            assert bound["bucket_idx"] == 0
            assert bound["buckets"] == 24
            assert bound["due_cutoff"] == midnight

    # Negative self-test: uncast `unknown - interval` must be rejected by the contract.
    bad_sql, bad_params = _bucket_query(
        tenant_id="trustforge", as_of=midnight, horizons=("T+1",),
        market_data_variant="latest_official", revision_window_days=45,
        revision_buckets=24, count_only=True,
    )
    with pytest.raises(AssertionError, match="requires ::timestamptz"):
        _bind_cte_params(
            bad_sql.replace("%s::timestamptz -", "%s -"), bad_params
        )

    # remaining > 0 path at 00:00 UTC through the full runner + store stack.
    calendar = _utc_calendar(days=10)
    preds = [_fast_analysis(f"m-{i:02d}", _ts("2026-07-01T12:00:00Z")) for i in range(8)]
    store = _SimulatedPgStore(preds, revision_buckets=24)
    runner = DelayedOutcomeRunner(
        store=store, authority=InMemoryAuthority({"BTC": calendar}),
        config=RunnerConfig(market_data_variant="latest_official"),
    )
    summary = runner.run(as_of=midnight, horizons=("T+1",), limit=10)
    assert summary["failed"] == 0
    assert summary["status"] == "completed"
    assert summary["predictions_scanned"] == 8


def test_recoverable_unavailable_reenters_hourly_edf_after_one_hour():
    calendar = _xnys_calendar()
    analysis = _analysis()
    start = _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z")
    late_target = _price(calendar, "2026-07-02", "110.00000000", "2026-07-06T00:30:00Z")
    authority = InMemoryAuthority({"XYZ": calendar}, [start])
    store = _SimulatedPgStore([analysis], revision_buckets=24)
    runner = DelayedOutcomeRunner(
        store=store, authority=authority, config=RunnerConfig(market_data_variant="latest_official"),
    )
    t0 = _ts("2026-07-06T00:00:00.000001Z")
    first = runner.run(as_of=t0, horizons=("T+1",))
    assert first["created"] == 1
    v1 = next(iter(store._outcomes.values()))
    assert v1.payload["reason_code"] == "LATE_AFTER_CUTOFF"

    # 30m later: 1h recovery cooldown has not elapsed -> not selected by EDF.
    cooldown = runner.run(as_of=t0 + timedelta(minutes=30), horizons=("T+1",))
    assert cooldown["predictions_scanned"] == 0

    # After 1h with late data available: EDF picks it up immediately (no 24h bucket wait).
    authority.prices.append(late_target)
    recovered = runner.run(as_of=t0 + timedelta(hours=1, seconds=1), horizons=("T+1",))
    assert recovered["failed"] == 0
    assert recovered["superseded"] == 1
    v2 = max(store._outcomes.values(), key=lambda o: o.revision)
    assert v2.payload["maturity"] == "labeled"
    assert v2.payload["supersedes_outcome_id"] == v1.payload["outcome_id"]

    # Fresh unobserved due work sorts ahead of recovery-only work when limit is tight.
    fresh = _fast_analysis("an-fresh", _ts("2026-07-01T19:00:00Z"), coin="XYZ")
    store.add_predictions([fresh])
    store._outcomes.clear()
    store._by_key.clear()
    store._by_source.clear()
    for ev in (analysis,):
        DelayedOutcomeRunner(
            store=store, authority=InMemoryAuthority({"XYZ": calendar}, [start]),
            config=RunnerConfig(market_data_variant="latest_official"),
        )._observe_one(ev, horizon="T+1", as_of=t0, dry_run=False)
    listed = store.list_predictions(
        tenant_id="trustforge", as_of=t0 + timedelta(hours=2), limit=1, horizons=("T+1",),
        market_data_variant="latest_official",
    )
    assert [ev.payload["analysis_id"] for ev in listed] == ["an-fresh"]


def test_latest_official_rejects_stale_price_rollback():
    calendar = _xnys_calendar()
    analysis = _analysis()
    start = _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z")
    target_v1 = _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z")
    stale_target = _price(calendar, "2026-07-02", "90.00000000", "2026-07-02T20:30:00Z")
    authority = InMemoryAuthority({"XYZ": calendar}, [start, target_v1])
    store = InMemoryOutcomeStore([analysis])
    runner = _runner(store, authority, variant="latest_official")
    runner.run(as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",))
    v1 = next(iter(store.events.values()))

    # Authority snapshot loses v1 and rolls back to an older available_at -> fail closed.
    authority.prices = [start, stale_target]
    rolled_back = runner.run(as_of=_ts("2026-07-10T01:00:00Z"), horizons=("T+1",))
    assert rolled_back["failed"] == 1
    assert rolled_back["errors"][0]["error_code"] == "contract_validation_failed"
    assert len(store.events) == 1
    assert store.append_calls == 1

    # Same-timestamp official revision is legitimate and supersedes monotonically.
    same_ts = _price(calendar, "2026-07-02", "120.00000000", "2026-07-02T21:00:00Z")
    authority.prices = [start, same_ts]
    revised = runner.run(as_of=_ts("2026-07-10T02:00:00Z"), horizons=("T+1",))
    assert revised["failed"] == 0
    assert revised["superseded"] == 1
    v2 = max(store.events.values(), key=lambda o: o.revision)
    assert v2.revision == 2
    assert v2.payload["supersedes_outcome_id"] == v1.payload["outcome_id"]
    assert v2.payload["return_pct"] == "20.00000000"


def test_gcp_entrypoint_scrubs_env_writes_0600_tmpfs_and_execs_runner(tmp_path):
    import os
    import stat
    import subprocess
    import sys
    from unittest import mock

    from scripts import run_delayed_outcomes_gcp as entrypoint

    secret = "s3cr3t-r4-pw"
    with mock.patch.dict(
        os.environ,
        {"TRUSTFORGE_DB_PASSWORD": secret, "TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED": "1"},
        clear=True,
    ), mock.patch.object(sys, "argv", ["run_delayed_outcomes_gcp.py", "--dry-run", "--limit", "5"]), mock.patch(
        "os.execv"
    ) as exec_mock:
        entrypoint.main()
        exec_mock.assert_called_once_with(
            sys.executable,
            [sys.executable, "scripts/run_delayed_outcomes.py", "--dry-run", "--limit", "5"],
        )
        assert "TRUSTFORGE_DB_PASSWORD" not in os.environ
        pw_file = Path(os.environ["TRUSTFORGE_DATABASE_PASSWORD_FILE"])
        try:
            assert pw_file.name == f".tf-db-pw-{os.getpid()}"
            assert stat.S_IMODE(pw_file.stat().st_mode) == 0o600
            assert pw_file.read_text(encoding="utf-8") == f"{secret}\n"
            assert secret not in json.dumps(exec_mock.call_args.args)
        finally:
            pw_file.unlink(missing_ok=True)

    # Real child process: entrypoint must actually exec the runner (not exit after import).
    before = set(Path("/tmp").glob(".tf-db-pw-*"))
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(ROOT / "src"),
        "TRUSTFORGE_DB_PASSWORD": secret,
    }
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "run_delayed_outcomes_gcp.py"), "--dry-run"],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, err
        assert json.loads(out.strip())["status"] == "disabled"
        assert secret not in out + err
        child_pw = Path(f"/tmp/.tf-db-pw-{proc.pid}")
        assert child_pw.is_file()
        assert stat.S_IMODE(child_pw.stat().st_mode) == 0o600
    finally:
        for path in set(Path("/tmp").glob(".tf-db-pw-*")) - before:
            path.unlink(missing_ok=True)

    dockerfile = (ROOT / "Dockerfile.worker").read_text(encoding="utf-8")
    assert "COPY scripts/run_delayed_outcomes_gcp.py ./scripts/run_delayed_outcomes_gcp.py" in dockerfile
    runbook = (ROOT / "docs" / "runbooks" / "DELAYED-OUTCOMES-GCP-JOB.md").read_text(encoding="utf-8")
    assert '--args="scripts/run_delayed_outcomes_gcp.py,--dry-run,--limit,50"' in runbook
    for line in runbook.splitlines():
        if line.strip().startswith("--args="):
            assert ";" not in line


def test_invalid_schema_sqlstate_maps_to_store_unconfigured():
    from tests.test_delayed_outcome_runner import _SqlError

    err = _translate_store_exception(_SqlError("3F000"))
    assert isinstance(err, DelayedOutcomeRunnerError)
    assert err.code == "store_unconfigured"
    assert err.retryable is False


def test_cli_default_connect_factory_uses_injected_environ(tmp_path, monkeypatch, capsys):
    from scripts import run_delayed_outcomes as cli
    from tests.test_delayed_outcome_runner import _enabled_env, _xnys_calendar, InMemoryAuthority

    ambient_pw = tmp_path / "ambient_pw"
    ambient_pw.write_text("ambient-secret\n", encoding="utf-8")
    monkeypatch.setenv("TRUSTFORGE_DATABASE_HOST", "ambient-host")
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PASSWORD_FILE", str(ambient_pw))
    captured = {}

    class _FakeConn:
        def cursor(self):
            raise RuntimeError("stop before SQL")

    import psycopg

    def _fake_connect(**kwargs):
        captured.update(kwargs)
        return _FakeConn()

    monkeypatch.setattr(psycopg, "connect", _fake_connect)
    env = _enabled_env()
    env.pop("TRUSTFORGE_DATABASE_HOST", None)
    env.pop("TRUSTFORGE_DATABASE_PASSWORD_FILE", None)
    code = cli.main(
        ["--dry-run", "--as-of", "2026-07-03T00:00:00Z"],
        environ=env,
        authority=InMemoryAuthority({"XYZ": _xnys_calendar()}),
        store=None,
    )
    assert code == 2
    assert captured == {}
    assert json.loads(capsys.readouterr().out)["status"] == "store_unconfigured"
