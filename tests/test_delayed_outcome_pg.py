"""R3 regression tests for delayed_outcome_pg EDF scheduling and invariants (#1115)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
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


class _SimulatedPgStore(PostgresDelayedOutcomeStore):
    """Executes the real _candidate_query params against in-memory rows."""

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
                    horizons = params[0]
                    variant = params[1]
                    contract = params[2]
                    tenant = params[7]
                    as_of = _ts(params[8])
                    bucket_mode = "MD5(p.identity)" in sql
                    if bucket_mode:
                        window_days, buckets, bucket_idx = params[9], params[10], params[11]
                        req_count, due_cutoff = params[12], _ts(params[13])
                    else:
                        req_count, due_cutoff = params[9], _ts(params[10])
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
                            _ts(p.available_time) < as_of - timedelta(days=window_days)
                            or int(hashlib.md5(p.identity.encode()).hexdigest()[:7], 16) % buckets != bucket_idx
                        ):
                            continue
                        terminal_count = 0
                        dues = []
                        for idx, h in enumerate(horizons):
                            related = store._by_source.get(
                                (tenant, p.identity, variant, contract, h), ()
                            )
                            if any(store._is_terminal_row(o, variant) for o in related):
                                terminal_count += 1
                            if not any(o.payload.get("maturity") in {"labeled", "unavailable"} for o in related):
                                dues.append(_ts(p.available_time) + timedelta(days=(1, 7, 14)[idx]))
                        if terminal_count >= req_count:
                            continue
                        next_due = min(dues) if dues else None
                        if bucket_mode:
                            if next_due is None or next_due > due_cutoff:
                                matched.append((next_due, p.available_time, p.identity, p))
                        elif next_due is not None and next_due <= due_cutoff:
                            matched.append((next_due, p.available_time, p.identity, p))
                    matched.sort(key=lambda item: (item[0], item[1], item[2]))
                    if bucket_mode and "OFFSET %s" in sql:
                        chosen = [m[3] for m in matched[params[15] : params[15] + params[14]]]
                    elif bucket_mode and "SELECT COUNT(*)" in sql:
                        return _FakeCursor(row=(len(matched),))
                    else:
                        chosen = [m[3] for m in matched[: params[11]]]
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
