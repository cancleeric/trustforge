from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
from pathlib import Path
import random
import subprocess
import sys

import pytest

from scripts.run_delayed_outcomes import main as cli_main
from trustforge.analysis_quality_event import build_analysis_quality_event
from trustforge.calibration_dataset import (
    CalibrationDatasetPolicy,
    build_confidence_calibration_dataset,
)
from trustforge.delayed_outcome_labeler import (
    FixtureAuthorityRegistry,
    validate_canonical_delayed_outcome,
)
from trustforge.delayed_outcome_runner import (
    CONTRACT_VERSION,
    DELAYED_OUTCOMES_FLAG,
    EXIT_ITEM_FAILURE,
    EXIT_OK,
    EXIT_PRECONDITION_FAILED,
    AuthoritativePrice,
    CalendarSession,
    DelayedOutcomeRunner,
    DelayedOutcomeRunnerError,
    MarketDataSnapshot,
    PostgresDelayedOutcomeStore,
    RetryPolicy,
    RunnerConfig,
    TransientAuthorityError,
    TransientStoreError,
    VenueCalendar,
    _persist_decimal,
    canonical_price_content_hash,
    is_transient_error,
    logical_outcome_key,
    register_market_data_authority,
    resolve_market_data_authority,
    validate_production_authority,
)
from trustforge.learning_event_contract import (
    LearningEvent,
    LearningEventError,
    canonical_integrity_checksum,
    serialize_learning_event,
)
from trustforge.learning_event_store import LearningEventAppendLog
from trustforge.three_track_wiring import FLAG_NAME as THREE_TRACK_FLAG_NAME

ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _analysis(
    *,
    analysis_id: str = "an-1",
    tenant: str = "trustforge",
    coin: str = "XYZ",
    available: str = "2026-07-01T19:44:59Z",
    event_time: str = "2026-07-01T19:00:00Z",
    direction: str = "bullish",
    question: str = "Will it rise?",
) -> LearningEvent:
    evidence = [
        {
            "source": f"source-{i}",
            "fetched_at": "2026-07-01T19:00:00.000000Z",
            "content_reference": f"sha256:content-{i}",
            "related_claim": f"claim-{i}",
            "schema_version": "evidence.v1",
            "trust": 0.8,
        }
        for i in range(2)
    ]
    pit = {
        "event_time": event_time,
        "available_time": available,
        "as_of_time": available,
        "source_available_times": ["2026-07-01T19:00:00Z"],
    }
    provenance = {"source": "analysis-flow", "collector": "unit-test", "observed_at": available}
    return build_analysis_quality_event(
        {
            "analysis_id": analysis_id,
            "run_id": f"run-{analysis_id}",
            "question_id": f"q-{analysis_id}",
            "answer_id": f"a-{analysis_id}",
            "evidence_snapshot_id": canonical_integrity_checksum(evidence),
            "evidence_snapshot": evidence,
            "question": question,
            "tenant_id": tenant,
            "coin": coin,
            "mode": "formal",
            "question_type": "direction",
            "event_time": event_time,
            "available_time": available,
            "as_of_time": available,
            "source_available_times": ["2026-07-01T19:00:00Z"],
            "provenance": provenance,
            "confidence": {"raw": 0.7, "calibrated": 0.6},
            "decision": {"direction": direction, "state": "buy"},
            "evidence_stats": {
                "supporting_count": 2,
                "contrarian_count": 0,
                "evidence_count": 2,
                "average_trust": 0.8,
                "independent_source_count": 2,
                "source_distribution": {"news": 2},
            },
            "quality": {"freshness": "ok", "conflict": "low", "missingness": 0.0, "completeness": "complete"},
            "versions": {
                "contract": "analysis-quality.v1",
                "schema": "analysis-quality.v1",
                "kernel": "learning-event.v1",
                "scoring": "s1",
                "evidence": "e1",
                "model": "m1",
                "prompt": "p1",
                "policy": "po1",
                "rule": "r1",
            },
            "stage_metrics": [{"stage": "kernel", "latency_ms": 1, "status": "complete", "attempts": 1, "failure": None}],
            "failure": {"status": "complete", "failed_stage": None, "code": None, "message": None, "retryable": False},
        },
        trusted_tenant_id=tenant,
        trusted_pit=pit,
        trusted_provenance=provenance,
    )


def _xnys_calendar() -> VenueCalendar:
    def open_day(label: str, close: str = "20:00:00") -> CalendarSession:
        return CalendarSession(label, "open", f"{label}T{close}Z")

    return VenueCalendar(
        calendar_id="equity:XNYS:official-2026",
        timezone="America/New_York",
        version_available_at="2026-06-01T00:00:00Z",
        continuous_24_7=False,
        prediction_cutoff_minutes=15,
        publication_lag_hours=4,
        sessions=(
            open_day("2026-07-01"),
            open_day("2026-07-02"),
            open_day("2026-07-03", "17:00:00"),
            CalendarSession("2026-07-04", "closed", None),
            CalendarSession("2026-07-05", "closed", None),
            CalendarSession("2026-07-06", "closed", None),
            open_day("2026-07-07"),
            open_day("2026-07-08"),
            open_day("2026-07-09"),
            open_day("2026-07-10"),
            open_day("2026-07-13"),
            open_day("2026-07-14"),
            open_day("2026-07-15"),
            open_day("2026-07-16"),
            open_day("2026-07-17"),
            open_day("2026-07-20"),
            open_day("2026-07-21"),
            open_day("2026-07-22"),
        ),
    )


def _utc_calendar(days: int = 20) -> VenueCalendar:
    base = datetime(2026, 7, 1, tzinfo=UTC)
    return VenueCalendar(
        calendar_id="crypto:UTC:official-v1",
        timezone="UTC",
        version_available_at="2026-06-01T00:00:00Z",
        continuous_24_7=True,
        prediction_cutoff_minutes=5,
        publication_lag_hours=1,
        sessions=tuple(
            CalendarSession(
                (base + timedelta(days=i)).date().isoformat(),
                "open",
                _iso(base + timedelta(days=i + 1)),
            )
            for i in range(days)
        ),
    )


def _price(
    calendar: VenueCalendar,
    label: str,
    close: str,
    available: str,
    *,
    provider: str = "approved-exchange-close",
    dataset: str = "official-daily-close-v2",
    methodology: str = "corp-action-split-adj-v1",
) -> AuthoritativePrice:
    close_at = next(s.scheduled_close_at for s in calendar.sessions if s.label == label)
    item = AuthoritativePrice(
        session_label=label,
        adjusted_close=close,
        event_at=close_at or "",
        available_at=available,
        provider=provider,
        dataset_version=dataset,
        methodology_version=methodology,
        content_hash="sha256:" + "0" * 64,
    )
    return replace(item, content_hash=canonical_price_content_hash(item))


class InMemoryAuthority:
    def __init__(self, calendars: dict[str, VenueCalendar], prices: list[AuthoritativePrice] | None = None):
        self.authority_id = "approved-pit-authority-v1"
        self.calendars = calendars
        self.prices = list(prices or [])
        self.calendar_errors: list[BaseException] = []
        self.price_errors: list[BaseException] = []
        self.calendar_calls = 0
        self.price_calls = 0

    def calendar_for(self, instrument: str, *, as_of: datetime) -> VenueCalendar | None:
        self.calendar_calls += 1
        if self.calendar_errors:
            raise self.calendar_errors.pop(0)
        calendar = self.calendars.get(instrument)
        if calendar is None or _ts(calendar.version_available_at) > as_of:
            return None
        return calendar

    def price_snapshot(
        self,
        instrument: str,
        session_labels: tuple[str, ...],
        *,
        as_of: datetime,
    ) -> MarketDataSnapshot:
        self.price_calls += 1
        if self.price_errors:
            raise self.price_errors.pop(0)
        calendar = self.calendars[instrument]
        rendered_as_of = as_of.astimezone(UTC).isoformat().replace("+00:00", "Z")
        return MarketDataSnapshot(
            authority_id=self.authority_id,
            instrument=instrument,
            calendar_digest=calendar.manifest_digest,
            as_of=rendered_as_of,
            prices=tuple(p for p in self.prices if p.session_label in session_labels),
        )


class InMemoryOutcomeStore:
    def __init__(self, predictions: list[LearningEvent] | None = None):
        self.predictions = list(predictions or [])
        self.events: dict[str, LearningEvent] = {}
        self.append_calls = 0
        self.list_calls = 0
        self.current_calls = 0
        self.race_once: LearningEvent | None = None

    def list_predictions(
        self,
        *,
        tenant_id: str,
        as_of: datetime,
        limit: int,
        horizons: tuple[str, ...] = ("T+1", "T+7", "T+14"),
        market_data_variant: str = "as_first_known",
    ) -> list[LearningEvent]:
        self.list_calls += 1
        visible = []
        for ev in self.predictions:
            if ev.tenant_id != tenant_id or _ts(ev.available_time) > as_of:
                continue
            terminal = sum(
                1
                for h in horizons
                if (prev := self.current_outcome(
                    tenant_id=tenant_id, analysis_id=str(ev.payload["analysis_id"]),
                    horizon=h, contract_version=CONTRACT_VERSION,
                    market_data_variant=market_data_variant,
                )) is not None and _is_terminal_event(prev, market_data_variant)
            )
            if terminal < len(horizons):
                visible.append(ev)
        visible.sort(key=lambda ev: ev.identity)
        visible.sort(key=lambda ev: ev.available_time, reverse=True)
        return visible[:limit]

    def current_outcome(
        self,
        *,
        tenant_id: str,
        analysis_id: str,
        horizon: str,
        contract_version: str,
        market_data_variant: str,
    ) -> LearningEvent | None:
        self.current_calls += 1
        matches = [
            ev for ev in self.events.values()
            if ev.kind == "delayed_outcome"
            and ev.tenant_id == tenant_id
            and ev.payload["analysis_id"] == analysis_id
            and ev.payload["horizon"] == horizon
            and ev.payload["contract_version"] == contract_version
            and ev.payload["market_data_variant"] == market_data_variant
        ]
        return max(matches, key=lambda ev: ev.revision) if matches else None

    def append(self, event: LearningEvent) -> str:
        self.append_calls += 1
        if self.race_once is not None:
            competing = self.race_once
            self.race_once = None
            self.events[competing.identity] = competing
            raise TransientStoreError("concurrent_outcome_revision")
        existing = self.events.get(event.identity)
        if existing is not None:
            if serialize_learning_event(existing) == serialize_learning_event(event):
                return "idempotent"
            raise LearningEventError("identity conflict")
        for item in self.events.values():
            if (
                item.kind == event.kind == "delayed_outcome"
                and item.tenant_id == event.tenant_id
                and item.payload["analysis_id"] == event.payload["analysis_id"]
                and item.payload["horizon"] == event.payload["horizon"]
                and item.payload["market_data_variant"] == event.payload["market_data_variant"]
                and item.revision == event.revision
            ):
                raise TransientStoreError("concurrent_outcome_revision")
        self.events[event.identity] = event
        return "created"


def _is_terminal_event(previous: LearningEvent, variant: str) -> bool:
    maturity = previous.payload.get("maturity")
    if maturity == "labeled":
        return variant == "as_first_known"
    if maturity == "unavailable":
        if previous.payload.get("reason_code") == "CALENDAR_GAP":
            return False
        if variant == "as_first_known":
            return True
        return previous.payload.get("reason_code") == "INVALID_PREDICTION_TIMELINE"
    return False


def _enabled_env(**extra: str) -> dict[str, str]:
    return {THREE_TRACK_FLAG_NAME: "1", DELAYED_OUTCOMES_FLAG: "1", **extra}


def _runner(
    store: InMemoryOutcomeStore,
    authority: InMemoryAuthority,
    *,
    variant: str = "as_first_known",
    retry_policy: RetryPolicy | None = None,
    sleep=None,
    monotonic=None,
    rng: random.Random | None = None,
) -> DelayedOutcomeRunner:
    kwargs = {}
    if sleep is not None:
        kwargs["sleep"] = sleep
    if monotonic is not None:
        kwargs["monotonic"] = monotonic
    return DelayedOutcomeRunner(
        store=store,
        authority=authority,
        config=RunnerConfig(market_data_variant=variant),
        retry_policy=retry_policy or RetryPolicy(jitter_ratio=0),
        rng=rng or random.Random(7),
        **kwargs,
    )


def test_disabled_by_default_has_zero_side_effects(capsys):
    exploding_authority = InMemoryAuthority({})
    exploding_store = InMemoryOutcomeStore([_analysis()])

    def forbidden_connect():
        raise AssertionError("disabled run attempted to configure DB")

    for env in (
        {},
        {THREE_TRACK_FLAG_NAME: "1"},
        {DELAYED_OUTCOMES_FLAG: "1"},
        {THREE_TRACK_FLAG_NAME: "0", DELAYED_OUTCOMES_FLAG: "1"},
        {THREE_TRACK_FLAG_NAME: "1", DELAYED_OUTCOMES_FLAG: "off"},
    ):
        code = cli_main(
            ["--dry-run"],
            environ=env,
            authority=exploding_authority,
            store=exploding_store,
            connect_factory=forbidden_connect,
        )
        assert code == EXIT_OK
        summary = json.loads(capsys.readouterr().out)
        assert summary["status"] == "disabled"
        assert summary["created"] == 0
        assert summary["closed"] == 0
    assert exploding_store.list_calls == 0
    assert exploding_store.append_calls == 0
    assert exploding_authority.calendar_calls == 0


def test_disabled_subprocess_entrypoint_needs_no_db_or_network():
    env = {"PATH": str(Path(sys.executable).parent), "PYTHONPATH": str(ROOT / "src")}
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_delayed_outcomes.py")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(proc.stdout.strip())
    assert summary["status"] == "disabled"


@pytest.mark.parametrize("selector", ["", "none", "fixture", "fixture-provider", "synthetic-feed"])
def test_enabled_without_production_authority_fails_closed(selector, capsys):
    store = InMemoryOutcomeStore([_analysis()])
    env = _enabled_env()
    if selector:
        env["TRUSTFORGE_MARKET_DATA_AUTHORITY"] = selector
    code = cli_main(["--as-of", "2026-07-03T00:00:00Z"], environ=env, store=store)
    assert code == EXIT_PRECONDITION_FAILED
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "authority_unconfigured"
    assert store.list_calls == 0
    assert store.append_calls == 0


def test_fixture_registry_cannot_masquerade_as_production_authority(capsys):
    store = InMemoryOutcomeStore([_analysis()])
    fixture_registry = FixtureAuthorityRegistry(
        instrument="XYZ",
        calendar_manifest_digest="sha256:" + "a" * 64,
        price_records=(),
    )
    code = cli_main(
        ["--as-of", "2026-07-03T00:00:00Z"],
        environ=_enabled_env(),
        authority=fixture_registry,
        store=store,
    )
    assert code == EXIT_PRECONDITION_FAILED
    assert json.loads(capsys.readouterr().out)["status"] == "authority_unconfigured"
    assert store.list_calls == 0

    # Fixture calendar / provider lineage injected behind a non-fixture name is also refused.
    calendar = replace(_xnys_calendar(), calendar_id="equity:XNYS:fixture-v1")
    authority = InMemoryAuthority({"XYZ": calendar})
    runner = _runner(store, authority)
    summary = runner.run(as_of=_ts("2026-07-03T00:00:00Z"))
    assert summary["failed"] == 3
    assert {err["error_code"] for err in summary["errors"]} == {"contract_validation_failed"}
    assert store.append_calls == 0


def test_fixture_price_lineage_cannot_close_production_outcome():
    calendar = _xnys_calendar()
    analysis = _analysis()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z", provider="fixture-provider"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z", provider="fixture-provider"),
    ]
    store = InMemoryOutcomeStore([analysis])
    summary = _runner(store, InMemoryAuthority({"XYZ": calendar}, prices)).run(
        as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",)
    )
    assert summary["failed"] == 1
    assert summary["created"] == 0
    assert summary["errors"][0]["error_code"] == "contract_validation_failed"
    assert store.append_calls == 0


def test_enabled_without_postgres_config_fails_closed(capsys):
    calendar = _xnys_calendar()
    authority = InMemoryAuthority({"XYZ": calendar})
    code = cli_main(
        ["--as-of", "2026-07-03T00:00:00Z"],
        environ=_enabled_env(),
        authority=authority,
    )
    assert code == EXIT_PRECONDITION_FAILED
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "store_unconfigured"
    assert authority.calendar_calls == 0


def test_xnys_t1_t7_t14_due_boundaries_and_session_resolution():
    calendar = _xnys_calendar()
    analysis = _analysis()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
        _price(calendar, "2026-07-13", "121.00000000", "2026-07-13T21:00:00Z"),
        _price(calendar, "2026-07-22", "133.10000000", "2026-07-22T21:00:00Z"),
    ]
    authority = InMemoryAuthority({"XYZ": calendar}, prices)

    before = _runner(InMemoryOutcomeStore([analysis]), authority).run(
        as_of=_ts("2026-07-02T23:59:59.999999Z")
    )
    assert before["created"] == 0
    assert before["not_due"] == 3
    assert before["due_by_horizon"] == {"T+1": 0, "T+7": 0, "T+14": 0}

    store = InMemoryOutcomeStore([analysis])
    runner = _runner(store, authority)
    t1 = runner.run(as_of=_ts("2026-07-03T00:00:00Z"))
    assert t1["created"] == 1
    assert t1["closed"] == 1
    assert t1["not_due"] == 2
    assert t1["due_by_horizon"] == {"T+1": 1, "T+7": 0, "T+14": 0}

    t7 = runner.run(as_of=_ts("2026-07-14T00:00:00Z"))
    assert t7["created"] == 1
    assert t7["already_terminal"] == 1
    assert t7["not_due"] == 1
    assert t7["due_by_horizon"] == {"T+1": 1, "T+7": 1, "T+14": 0}

    not_yet_t14 = runner.run(as_of=_ts("2026-07-22T00:00:00Z"))
    assert not_yet_t14["created"] == 0
    assert not_yet_t14["not_due"] == 1

    t14 = runner.run(as_of=_ts("2026-07-23T00:00:00Z"))
    assert t14["created"] == 1
    assert t14["already_terminal"] == 2
    assert t14["due_by_horizon"] == {"T+1": 1, "T+7": 1, "T+14": 1}

    outcomes = sorted(store.events.values(), key=lambda ev: ev.payload["horizon"])
    by_horizon = {ev.payload["horizon"]: ev for ev in outcomes}
    assert by_horizon["T+1"].payload["target_session"] == "2026-07-02"
    assert by_horizon["T+1"].payload["return_pct"] == "10.00000000"
    assert by_horizon["T+7"].payload["target_session"] == "2026-07-13"
    assert by_horizon["T+7"].payload["return_pct"] == "21.00000000"
    assert by_horizon["T+14"].payload["target_session"] == "2026-07-22"
    assert by_horizon["T+14"].payload["return_pct"] == "33.10000000"
    for event in outcomes:
        assert event.kind == "delayed_outcome"
        assert event.payload["eligible_as_evidence"] is False
        assert event.payload["classification"] == "non_evidentiary_outcome"
        assert event.provenance["source"] == "delayed-outcome-runner"
        assert event.provenance["source_record"]["fixture_only"] is False
        assert "evidence_id" not in event.payload


def test_24_7_utc_calendar_cutoff_and_t7_t14_due():
    calendar = _utc_calendar()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-02T00:10:00Z"),
        _price(calendar, "2026-07-08", "107.00000000", "2026-07-09T00:10:00Z"),
        _price(calendar, "2026-07-15", "114.00000000", "2026-07-16T00:10:00Z"),
    ]
    exact_cutoff = _analysis(analysis_id="an-crypto", coin="BTC", available="2026-07-01T23:55:00Z")
    store = InMemoryOutcomeStore([exact_cutoff])
    summary = _runner(store, InMemoryAuthority({"BTC": calendar}, prices)).run(
        as_of=_ts("2026-07-16T01:00:00Z")
    )
    assert summary["created"] == 3
    assert summary["closed"] == 2
    assert summary["due_by_horizon"] == {"T+1": 1, "T+7": 1, "T+14": 1}
    by_horizon = {ev.payload["horizon"]: ev.payload for ev in store.events.values()}
    assert by_horizon["T+1"]["start_session"] == "2026-07-01"
    assert by_horizon["T+1"]["target_session"] == "2026-07-02"
    assert by_horizon["T+1"]["maturity"] == "unavailable"
    assert by_horizon["T+1"]["reason_code"] == "TARGET_CLOSE_MISSING"
    assert by_horizon["T+7"]["target_session"] == "2026-07-08"
    assert by_horizon["T+7"]["return_pct"] == "7.00000000"
    assert by_horizon["T+14"]["target_session"] == "2026-07-15"
    assert by_horizon["T+14"]["return_pct"] == "14.00000000"

    late_prediction = _analysis(
        analysis_id="an-late", coin="BTC", available="2026-07-01T23:55:00.000001Z"
    )
    late_store = InMemoryOutcomeStore([late_prediction])
    _runner(late_store, InMemoryAuthority({"BTC": calendar}, prices)).run(
        as_of=_ts("2026-07-04T01:00:00Z"), horizons=("T+1",)
    )
    late_outcome = next(iter(late_store.events.values())).payload
    assert late_outcome["start_session"] == "2026-07-02"
    assert late_outcome["target_session"] == "2026-07-03"
    assert late_outcome["maturity"] == "pending"


def test_rerun_idempotency_and_monotonic_revision_chain():
    calendar = _xnys_calendar()
    analysis = _analysis()
    start = _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z")
    target = _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z")
    revised_target = _price(calendar, "2026-07-02", "120.00000000", "2026-07-03T02:00:00Z")
    authority = InMemoryAuthority({"XYZ": calendar}, [start])

    store = InMemoryOutcomeStore([analysis])
    runner = _runner(store, authority)
    first = runner.run(as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",))
    assert first["created"] == 1
    v1 = next(iter(store.events.values()))
    assert v1.payload["maturity"] == "pending"
    assert v1.payload["reason_code"] == "WAITING_LATE_DATA_CUTOFF"
    assert v1.revision == 1
    assert v1.payload["supersedes_outcome_id"] is None

    # Exact batch rerun: no new revision, no duplicate write.
    rerun = runner.run(as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",))
    assert rerun["idempotent"] == 1
    assert rerun["created"] == 0
    assert len(store.events) == 1

    # Same pending observation one hour later is still idempotent.
    still_pending = runner.run(as_of=_ts("2026-07-03T01:00:00Z"), horizons=("T+1",))
    assert still_pending["idempotent"] == 1
    assert len(store.events) == 1

    # Target close arrives -> v2 labeled superseding v1.
    authority.prices.append(target)
    closed = runner.run(as_of=_ts("2026-07-03T02:00:00Z"), horizons=("T+1",))
    assert closed["superseded"] == 1
    assert closed["closed"] == 1
    v2 = max(store.events.values(), key=lambda ev: ev.revision)
    assert v2.revision == 2
    assert v2.payload["maturity"] == "labeled"
    assert v2.payload["supersedes_outcome_id"] == v1.payload["outcome_id"]
    assert v2.payload["return_pct"] == "10.00000000"

    # Provider revision arrives later: as_first_known stays terminal and immutable.
    # Store-level terminal filtering excludes it from the scan budget entirely.
    authority.prices.append(revised_target)
    terminal = runner.run(as_of=_ts("2026-07-03T04:00:00Z"), horizons=("T+1",))
    assert terminal["predictions_scanned"] == 0
    assert terminal["created"] == 0
    assert len(store.events) == 2
    assert max(store.events.values(), key=lambda ev: ev.revision).payload["return_pct"] == "10.00000000"

    # latest_official appends an immutable successor when the official close is revised.
    latest_store = InMemoryOutcomeStore([analysis])
    latest_authority = InMemoryAuthority({"XYZ": calendar}, [start, target])
    latest_runner = _runner(latest_store, latest_authority, variant="latest_official")
    first_latest = latest_runner.run(as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",))
    assert first_latest["created"] == 1
    unchanged = latest_runner.run(as_of=_ts("2026-07-03T02:00:00Z"), horizons=("T+1",))
    assert unchanged["idempotent"] == 1
    latest_authority.prices.append(revised_target)
    latest = latest_runner.run(as_of=_ts("2026-07-03T04:00:00Z"), horizons=("T+1",))
    assert latest["superseded"] == 1
    assert len(latest_store.events) == 2
    v2_latest = max(latest_store.events.values(), key=lambda ev: ev.revision)
    v1_latest = min(latest_store.events.values(), key=lambda ev: ev.revision)
    assert v1_latest.payload["return_pct"] == "10.00000000"
    assert v2_latest.revision == 2
    assert v2_latest.payload["return_pct"] == "20.00000000"
    assert v2_latest.payload["supersedes_outcome_id"] == v1_latest.payload["outcome_id"]


def test_72h_late_cutoff_and_d8_recovery_revision():
    calendar = _xnys_calendar()
    analysis = _analysis()
    start = _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z")
    late_target = _price(calendar, "2026-07-02", "110.00000000", "2026-07-06T00:00:01Z")
    authority = InMemoryAuthority({"XYZ": calendar}, [start])

    first_known_store = InMemoryOutcomeStore([analysis])
    first_known = _runner(first_known_store, authority)
    at_cutoff = first_known.run(as_of=_ts("2026-07-06T00:00:00Z"), horizons=("T+1",))
    assert at_cutoff["idempotent"] == 0
    v1 = next(iter(first_known_store.events.values()))
    assert v1.payload["maturity"] == "pending"

    after_cutoff = first_known.run(as_of=_ts("2026-07-06T00:00:00.000001Z"), horizons=("T+1",))
    assert after_cutoff["superseded"] == 1
    v2 = max(first_known_store.events.values(), key=lambda ev: ev.revision)
    assert v2.payload["maturity"] == "unavailable"
    assert v2.payload["reason_code"] == "TARGET_CLOSE_MISSING"

    authority.prices.append(late_target)
    terminal = first_known.run(as_of=_ts("2026-07-06T02:00:00Z"), horizons=("T+1",))
    assert terminal["predictions_scanned"] == 0
    assert terminal["created"] == 0
    assert len(first_known_store.events) == 2

    # latest_official recovers via an immutable labeled successor (D8).
    official_store = InMemoryOutcomeStore([analysis])
    authority_official = InMemoryAuthority({"XYZ": calendar}, [start])
    official = _runner(official_store, authority_official, variant="latest_official")
    official.run(as_of=_ts("2026-07-06T00:00:00.000001Z"), horizons=("T+1",))
    u1 = next(iter(official_store.events.values()))
    assert u1.payload["maturity"] == "unavailable"
    assert u1.payload["reason_code"] == "LATE_AFTER_CUTOFF"

    waiting = official.run(as_of=_ts("2026-07-06T00:30:00Z"), horizons=("T+1",))
    assert waiting["idempotent"] == 1
    assert len(official_store.events) == 1

    authority_official.prices.append(late_target)
    recovered = official.run(as_of=_ts("2026-07-06T01:00:00Z"), horizons=("T+1",))
    assert recovered["superseded"] == 1
    r2 = max(official_store.events.values(), key=lambda ev: ev.revision)
    assert r2.revision == 2
    assert r2.payload["maturity"] == "labeled"
    assert r2.payload["reason_code"] == "LATE_AFTER_CUTOFF"
    assert r2.payload["supersedes_outcome_id"] == u1.payload["outcome_id"]
    assert r2.payload["return_pct"] == "10.00000000"

    # Late-after-cutoff data without an unavailable predecessor fails closed.
    orphan_store = InMemoryOutcomeStore([analysis])
    orphan = _runner(orphan_store, InMemoryAuthority({"XYZ": calendar}, [start, late_target]))
    orphan_summary = orphan.run(as_of=_ts("2026-07-06T01:00:00Z"), horizons=("T+1",))
    assert orphan_summary["failed"] == 1
    assert orphan_summary["errors"][0]["error_code"] == "contract_validation_failed"
    assert orphan_store.append_calls == 0


def test_dry_run_lists_due_predictions_and_performs_zero_writes(capsys):
    calendar = _xnys_calendar()
    analysis = _analysis()
    recent = _analysis(analysis_id="an-recent", available="2026-07-02T19:00:00Z")
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
    ]
    authority = InMemoryAuthority({"XYZ": calendar}, prices)
    store = InMemoryOutcomeStore([analysis, recent])

    def exploding_append(event):
        raise AssertionError("dry-run must not append")

    store.append = exploding_append  # type: ignore[method-assign]
    code = cli_main(
        ["--dry-run", "--as-of", "2026-07-03T00:00:00Z", "--horizon", "T+1"],
        environ=_enabled_env(),
        authority=authority,
        store=store,
    )
    assert code == EXIT_OK
    summary = json.loads(capsys.readouterr().out)
    assert summary["dry_run"] is True
    assert summary["predictions_scanned"] == 2
    assert summary["created"] == 0
    assert summary["closed"] == 0
    assert summary["would_create"] == 1
    assert summary["would_close"] == 1
    assert summary["not_due"] == 1
    assert summary["due_by_horizon"] == {"T+1": 1, "T+7": 0, "T+14": 0}
    assert len(summary["dry_run_items"]) == 2
    assert "an-1" not in json.dumps(summary)


def test_limit_and_horizon_bounds_fail_closed(capsys):
    calendar = _xnys_calendar()
    authority = InMemoryAuthority({"XYZ": calendar})
    store = InMemoryOutcomeStore([_analysis(analysis_id=f"an-{i}") for i in range(5)])
    for bad_limit in ("0", "1001", "-3"):
        code = cli_main(
            ["--limit", bad_limit],
            environ=_enabled_env(),
            authority=authority,
            store=store,
        )
        assert code == EXIT_PRECONDITION_FAILED
        assert json.loads(capsys.readouterr().out)["status"] == "invalid_configuration"
    assert store.list_calls == 0

    code = cli_main(
        ["--limit", "2", "--horizon", "T+7", "--as-of", "2026-07-03T00:00:00Z"],
        environ=_enabled_env(),
        authority=authority,
        store=store,
    )
    assert code == EXIT_OK
    summary = json.loads(capsys.readouterr().out)
    assert summary["predictions_scanned"] == 2
    assert summary["not_due"] == 2
    assert store.list_calls == 1


def test_bounded_retry_backoff_jitter_and_per_item_isolation(capsys):
    calendar = _xnys_calendar()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
    ]
    flaky = InMemoryAuthority({"XYZ": calendar}, prices)
    flaky.calendar_errors = [
        TransientAuthorityError(),
        TransientAuthorityError(),
    ]
    sleeps: list[float] = []
    policy = RetryPolicy(
        max_attempts=3, base_delay_seconds=1.0, max_delay_seconds=4.0,
        total_budget_seconds=20.0, jitter_ratio=0.25,
    )
    expected_rng = random.Random(11)
    expected = [
        min(4.0, max(0.0, 1.0 + expected_rng.uniform(-1.0, 1.0) * 0.25)),
        min(4.0, max(0.0, 2.0 + expected_rng.uniform(-1.0, 1.0) * 0.50)),
    ]
    summary = _runner(
        InMemoryOutcomeStore([_analysis()]),
        flaky,
        retry_policy=policy,
        sleep=sleeps.append,
        rng=random.Random(11),
    ).run(as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",))
    assert summary["created"] == 1
    assert sleeps == pytest.approx(expected)
    assert 0.75 <= sleeps[0] <= 1.25 and 1.5 <= sleeps[1] <= 2.5

    # Exhausted transient item fails in isolation; healthy item still closes and CLI exits 1.
    mixed = InMemoryAuthority({"XYZ": calendar, "BAD": calendar}, prices)
    healthy = _analysis(analysis_id="an-healthy", coin="XYZ")
    poisoned = _analysis(analysis_id="an-poisoned", coin="BAD")
    real_snapshot = mixed.price_snapshot

    def selective_snapshot(instrument, session_labels, *, as_of):
        if instrument == "BAD":
            selective_snapshot.calls += 1
            raise TransientAuthorityError()
        return real_snapshot(instrument, session_labels, as_of=as_of)

    selective_snapshot.calls = 0
    mixed.price_snapshot = selective_snapshot  # type: ignore[method-assign]
    mixed_store = InMemoryOutcomeStore([poisoned, healthy])
    code = cli_main(
        ["--as-of", "2026-07-03T00:00:00Z", "--horizon", "T+1"],
        environ=_enabled_env(),
        authority=mixed,
        store=mixed_store,
        sleep=lambda _s: None,
        rng=random.Random(3),
    )
    assert code == EXIT_ITEM_FAILURE
    mixed_summary = json.loads(capsys.readouterr().out)
    assert mixed_summary["status"] == "completed_with_failures"
    assert mixed_summary["failed"] == 1
    assert mixed_summary["created"] == 1
    assert mixed_summary["errors"] == [
        {
            "analysis_digest": hashlib.sha256(b"an-poisoned").hexdigest()[:16],
            "horizon": "T+1",
            "error_code": "retry_exhausted",
        }
    ]
    assert selective_snapshot.calls == 3  # bounded to max_attempts for poisoned only


def test_non_transient_contract_error_is_not_retried():
    calendar = _xnys_calendar()
    good = _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z")
    bad = replace(
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
        content_hash="sha256:" + "f" * 64,
    )
    authority = InMemoryAuthority({"XYZ": calendar}, [good, bad])
    sleeps: list[float] = []
    store = InMemoryOutcomeStore([_analysis(analysis_id="an-bad"), _analysis(analysis_id="an-ok")])
    summary = _runner(store, authority, sleep=sleeps.append).run(
        as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",)
    )
    assert summary["failed"] == 2  # both share the tampered snapshot, fail fast without retry
    assert summary["errors"][0]["error_code"] == "contract_validation_failed"
    assert sleeps == []
    assert authority.price_calls == 2


def test_retry_total_time_budget_stops_before_max_attempts():
    clock = {"now": 0.0}

    def monotonic() -> float:
        clock["now"] += 4.0
        return clock["now"]

    sleeps: list[float] = []
    calls = {"count": 0}

    def always_transient(_attempt: int) -> None:
        calls["count"] += 1
        raise TransientStoreError()

    with pytest.raises(DelayedOutcomeRunnerError) as exc_info:
        from trustforge.delayed_outcome_runner import execute_with_retry

        execute_with_retry(
            always_transient,
            policy=RetryPolicy(
                max_attempts=5, base_delay_seconds=2.0, max_delay_seconds=8.0,
                total_budget_seconds=5.0, jitter_ratio=0,
            ),
            sleep=sleeps.append,
            monotonic=monotonic,
        )
    assert exc_info.value.code == "retry_budget_exhausted"
    assert calls["count"] < 5


def test_concurrent_revision_race_converges_idempotently():
    calendar = _xnys_calendar()
    analysis = _analysis()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
    ]
    authority = InMemoryAuthority({"XYZ": calendar}, prices)
    winner_store = InMemoryOutcomeStore([analysis])
    _runner(winner_store, authority).run(as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",))
    winner = next(iter(winner_store.events.values()))

    loser_store = InMemoryOutcomeStore([analysis])
    loser_store.race_once = winner
    summary = _runner(loser_store, authority).run(
        as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",)
    )
    assert summary["failed"] == 0
    # Retry re-reads the winning labeled v1 and converges without a duplicate write.
    assert summary["already_terminal"] == 1
    assert summary["created"] == 0
    assert len(loser_store.events) == 1
    assert next(iter(loser_store.events.values())).payload["outcome_id"] == winner.payload["outcome_id"]


class _FakeCursor:
    def __init__(self, *, row=None, rows=None, rowcount=0):
        self._row = row
        self._rows = rows or []
        self.rowcount = rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class _FakePgConn:
    def __init__(self, script):
        self.script = script
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        for match, result in self.script:
            if match in sql:
                if isinstance(result, BaseException):
                    raise result
                return result
        return _FakeCursor()


class _SqlError(Exception):
    def __init__(self, sqlstate: str):
        super().__init__("db error with postgresql://user:secret@host/db")
        self.sqlstate = sqlstate


def test_postgres_store_sql_idempotency_and_error_mapping():
    calendar = _xnys_calendar()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
    ]
    store = InMemoryOutcomeStore([_analysis()])
    _runner(store, InMemoryAuthority({"XYZ": calendar}, prices)).run(
        as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",)
    )
    event = next(iter(store.events.values()))
    encoded = serialize_learning_event(event)

    created_conn = _FakePgConn([("INSERT INTO trustforge.learning_events", _FakeCursor(rowcount=1))])
    pg = PostgresDelayedOutcomeStore(lambda: created_conn)
    assert pg.append(event) == "created"
    sql, params = created_conn.calls[0]
    assert "ON CONFLICT DO NOTHING" in sql
    assert event.identity not in sql
    assert params[0] == event.identity
    assert params[4] == 1
    assert params[5] == logical_outcome_key(
        tenant_id="trustforge", analysis_id="an-1", horizon="T+1", market_data_variant="as_first_known"
    )
    assert params[7] == encoded

    for raw in (encoded, json.loads(encoded)):
        idem_conn = _FakePgConn([
            ("INSERT INTO trustforge.learning_events", _FakeCursor(rowcount=0)),
            ("SELECT event_json", _FakeCursor(row=(raw,))),
        ])
        assert PostgresDelayedOutcomeStore(lambda: idem_conn).append(event) == "idempotent"

    race_conn = _FakePgConn([
        ("INSERT INTO trustforge.learning_events", _FakeCursor(rowcount=0)),
        ("SELECT event_json", _FakeCursor(row=None)),
    ])
    with pytest.raises(TransientStoreError, match="concurrent_outcome_revision"):
        PostgresDelayedOutcomeStore(lambda: race_conn).append(event)

    read_conn = _FakePgConn([("SELECT event_json", _FakeCursor(row=(encoded,)))])
    loaded = PostgresDelayedOutcomeStore(lambda: read_conn).current_outcome(
        tenant_id="trustforge", analysis_id="an-1", horizon="T+1",
        contract_version=CONTRACT_VERSION, market_data_variant="as_first_known",
    )
    assert loaded is not None and loaded.identity == event.identity
    assert "ORDER BY revision DESC LIMIT 1" in read_conn.calls[0][0]

    with pytest.raises(LearningEventError, match="logical key mismatch"):
        PostgresDelayedOutcomeStore(lambda: read_conn).current_outcome(
            tenant_id="trustforge", analysis_id="an-other", horizon="T+1",
            contract_version=CONTRACT_VERSION, market_data_variant="as_first_known",
        )

    list_conn = _FakePgConn([
        ("FROM trustforge.learning_events AS p", _FakeCursor(rows=[(serialize_learning_event(_analysis()),)]))
    ])
    predictions = PostgresDelayedOutcomeStore(lambda: list_conn).list_predictions(
        tenant_id="trustforge", as_of=_ts("2026-07-03T00:00:00Z"), limit=10
    )
    assert len(predictions) == 1
    assert "kind = 'historical_non_evidentiary'" in list_conn.calls[0][0]
    assert list_conn.calls[0][1][-1] == 10

    for sqlstate, expected_code, retryable in (
        ("40001", "store_transient", True),
        ("42P01", "store_unconfigured", False),
        ("42501", "store_unconfigured", False),
        ("XX000", "store_error", False),
    ):
        err_conn = _FakePgConn([("FROM trustforge.learning_events AS p", _SqlError(sqlstate))])
        with pytest.raises(DelayedOutcomeRunnerError) as exc_info:
            PostgresDelayedOutcomeStore(lambda: err_conn).list_predictions(
                tenant_id="trustforge", as_of=_ts("2026-07-03T00:00:00Z"), limit=10
            )
        assert exc_info.value.code == expected_code
        assert exc_info.value.retryable is retryable
        assert "secret" not in str(exc_info.value)


def test_logs_and_summary_never_leak_sensitive_data(caplog, capsys):
    calendar = _xnys_calendar()
    secret_marker = "supersecret-password"
    raw_analysis_id = "real-analysis-secret-job-42"
    raw_question = "Will BTC hit a secret target?"
    leaky_error = RuntimeError(
        f"postgresql://app:{secret_marker}@db.internal/trustforge failed for {raw_question}"
    )
    authority = InMemoryAuthority({"XYZ": calendar})
    authority.calendar_errors = [leaky_error]
    store = InMemoryOutcomeStore([
        _analysis(analysis_id=raw_analysis_id, question=raw_question)
    ])
    with caplog.at_level(logging.INFO):
        code = cli_main(
            ["--as-of", "2026-07-03T00:00:00Z", "--horizon", "T+1"],
            environ=_enabled_env(),
            authority=authority,
            store=store,
        )
    assert code == EXIT_ITEM_FAILURE
    captured = capsys.readouterr()
    combined = captured.out + captured.err + caplog.text
    for forbidden in (secret_marker, "db.internal", raw_analysis_id, raw_question, "postgresql://"):
        assert forbidden not in combined
    summary = json.loads(captured.out)
    assert summary["errors"][0]["error_code"] == "unexpected_item_error"
    assert summary["errors"][0]["analysis_digest"] == hashlib.sha256(raw_analysis_id.encode()).hexdigest()[:16]


def test_dockerfile_worker_packages_delayed_outcomes_entrypoint():
    dockerfile = (ROOT / "Dockerfile.worker").read_text(encoding="utf-8")
    assert (ROOT / "scripts" / "run_delayed_outcomes.py").is_file()
    assert "COPY scripts/run_delayed_outcomes.py ./scripts/run_delayed_outcomes.py" in dockerfile
    assert 'CMD ["python", "scripts/run_analysis_flow.py", "--daemon"]' in dockerfile


def test_backlog_over_limit_with_terminal_old_predictions_still_closes_new_ones():
    calendar = _xnys_calendar()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
    ]
    authority = InMemoryAuthority({"XYZ": calendar}, prices)
    old_predictions = [
        _analysis(analysis_id=f"old-{i:03d}") for i in range(250)
    ]
    store = InMemoryOutcomeStore(old_predictions)
    # Old predictions already closed on T+1 before the new batch arrives.
    for ev in old_predictions:
        runner = _runner(store, authority)
        runner._observe_one(ev, horizon="T+1", as_of=_ts("2026-07-03T00:00:00Z"), dry_run=False)
    assert len(store.events) == 250

    new_predictions = [
        _analysis(analysis_id=f"new-{i:03d}", available="2026-07-01T19:44:59Z")
        for i in range(5)
    ]
    store.predictions.extend(new_predictions)
    summary = _runner(store, authority).run(
        as_of=_ts("2026-07-03T00:00:00Z"), limit=200, horizons=("T+1",)
    )
    assert summary["failed"] == 0
    assert summary["predictions_scanned"] == 5
    assert summary["created"] == 5
    assert summary["closed"] == 5

    # Verify PostgreSQL SQL uses indexed source_event_identity + contract_version EDF.
    conn = _FakePgConn([("FROM trustforge.learning_events AS p", _FakeCursor(rows=[]))])
    PostgresDelayedOutcomeStore(lambda: conn).list_predictions(
        tenant_id="trustforge", as_of=_ts("2026-07-03T00:00:00Z"), limit=200, horizons=("T+1",)
    )
    sql, params = conn.calls[0]
    assert "p.event_json->'payload'->>'event_type' = 'analysis-quality.v1'" in sql
    assert "o.event_json->'payload'->>'source_event_identity' = p.identity" in sql
    assert "o.event_json->'payload'->>'contract_version' = %s" in sql
    assert "next_due_at ASC" in sql
    assert CONTRACT_VERSION in params
    assert params[-1] == 200


def test_non_analysis_quality_historical_event_does_not_abort_batch():
    calendar = _xnys_calendar()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
    ]
    authority = InMemoryAuthority({"XYZ": calendar}, prices)
    valid = _analysis(analysis_id="an-valid")
    store = InMemoryOutcomeStore([valid])
    runner = _runner(store, authority)
    runner._observe_one(valid, horizon="T+1", as_of=_ts("2026-07-03T00:00:00Z"), dry_run=False)
    legacy_event = replace(valid, payload={**valid.payload, "event_type": "legacy-note.v1"})
    store.predictions.append(legacy_event)

    # Even if a store returns the legacy row, Python skips it instead of aborting the batch.
    class _PermissiveStore(InMemoryOutcomeStore):
        def list_predictions(self, **kwargs):
            return [legacy_event, valid]

    permissive = _PermissiveStore([legacy_event, valid])
    permissive.events = store.events
    summary = _runner(permissive, authority).run(
        as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",)
    )
    assert summary["status"] == "completed"
    assert summary["failed"] == 0
    assert summary["skipped_ineligible"] == 1
    assert summary["already_terminal"] == 1

    list_conn = _FakePgConn([
        ("FROM trustforge.learning_events AS p", _FakeCursor(rows=[
            (serialize_learning_event(legacy_event),),
            (serialize_learning_event(valid),),
        ]))
    ])
    rows = PostgresDelayedOutcomeStore(lambda: list_conn).list_predictions(
        tenant_id="trustforge", as_of=_ts("2026-07-03T00:00:00Z"), limit=10
    )
    assert [ev.identity for ev in rows] == [valid.identity]


class _StatefulPgTable:
    def __init__(self):
        self.by_identity: dict[str, str] = {}
        self.by_logical_rev: dict[tuple[str, int], str] = {}

    def connect(self):
        table = self

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                if sql.startswith("INSERT INTO trustforge.learning_events"):
                    identity, _, _, _, revision, logical_key, _, event_json = params
                    if identity in table.by_identity or (logical_key, revision) in table.by_logical_rev:
                        return _FakeCursor(rowcount=0)
                    table.by_identity[identity] = event_json
                    table.by_logical_rev[(logical_key, revision)] = event_json
                    return _FakeCursor(rowcount=1)
                if "WHERE identity = %s" in sql:
                    raw = table.by_identity.get(params[0])
                    return _FakeCursor(row=(raw,) if raw is not None else None)
                if "WHERE logical_key = %s AND revision = %s" in sql:
                    raw = table.by_logical_rev.get((params[0], params[1]))
                    return _FakeCursor(row=(raw,) if raw is not None else None)
                if "ORDER BY revision DESC LIMIT 1" in sql:
                    matches = sorted(
                        ((rev, raw) for (lk, rev), raw in table.by_logical_rev.items() if lk == params[0]),
                        reverse=True,
                    )
                    return _FakeCursor(row=(matches[0][1],) if matches else None)
                raise AssertionError(f"unexpected SQL: {sql}")

        return _Conn()


class _HybridPgStore(PostgresDelayedOutcomeStore):
    def __init__(self, connect, predictions, *, stale_reads: int = 0):
        super().__init__(connect)
        self._preds = list(predictions)
        self._stale_reads = stale_reads

    def list_predictions(self, **kwargs):
        return list(self._preds)

    def current_outcome(self, **kwargs):
        if self._stale_reads > 0:
            self._stale_reads -= 1
            return None
        return super().current_outcome(**kwargs)


def test_concurrent_jobs_with_different_as_of_converge_via_postgres_store():
    calendar = _xnys_calendar()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
    ]
    authority = InMemoryAuthority({"XYZ": calendar}, prices)
    analysis = _analysis()
    table = _StatefulPgTable()

    first = _runner(_HybridPgStore(table.connect, [analysis]), authority).run(
        as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",)
    )
    assert first["created"] == 1

    # Second job had a stale pre-commit snapshot and runs 1s later: same identity,
    # different labeled_at/available_time bytes -> converges as idempotent, zero failures.
    second = _runner(
        _HybridPgStore(table.connect, [analysis], stale_reads=1), authority
    ).run(as_of=_ts("2026-07-03T00:00:01Z"), horizons=("T+1",))
    assert second["failed"] == 0
    assert second["idempotent"] == 1
    assert second["created"] == 0
    assert len(table.by_identity) == 1

    # A genuinely different payload under the SAME identity still fails closed.
    stored_event = next(iter(table.by_identity.values()))
    parsed = json.loads(stored_event)
    parsed["payload"]["return_pct"] = "99.00000000"
    tampered = replace(
        _HybridPgStore(table.connect, [analysis]).current_outcome(
            tenant_id="trustforge", analysis_id="an-1", horizon="T+1",
            contract_version=CONTRACT_VERSION, market_data_variant="as_first_known",
        ),
        payload=parsed["payload"],
    )
    with pytest.raises(LearningEventError, match="identity conflict"):
        PostgresDelayedOutcomeStore(table.connect).append(tampered)


def test_transient_error_classification_psycopg_and_sqlstates():
    OperationalError = type(
        "OperationalError", (Exception,), {"__module__": "psycopg", "sqlstate": None}
    )
    InterfaceError = type(
        "InterfaceError", (Exception,), {"__module__": "psycopg", "sqlstate": None}
    )
    assert is_transient_error(OperationalError("connection refused"))
    assert is_transient_error(InterfaceError("socket not ready"))
    assert is_transient_error(_SqlError("55P03"))
    assert is_transient_error(_SqlError("57014"))
    for permanent in ("42P01", "42501", "23514", "23503"):
        assert not is_transient_error(_SqlError(permanent))

    sleeps: list[float] = []
    calls = {"n": 0}

    def flaky(_attempt: int) -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise _SqlError("55P03")
        return "ok"

    from trustforge.delayed_outcome_runner import execute_with_retry

    result, attempts = execute_with_retry(
        flaky,
        policy=RetryPolicy(max_attempts=3, base_delay_seconds=0.1, jitter_ratio=0),
        sleep=sleeps.append,
    )
    assert result == "ok" and attempts == 3 and len(sleeps) == 2


def test_batch_deadline_stops_new_work_and_caps_retry_sleep(capsys):
    calendar = _xnys_calendar()
    authority = InMemoryAuthority({"XYZ": calendar})
    predictions = [_analysis(analysis_id=f"an-{i}") for i in range(4)]
    clock = {"t": 0.0}

    def monotonic() -> float:
        return clock["t"]

    def advancing_calendar(instrument: str, *, as_of: datetime):
        clock["t"] += 4.0
        return calendar

    authority.calendar_for = advancing_calendar  # type: ignore[method-assign]
    store = InMemoryOutcomeStore(predictions)
    runner = DelayedOutcomeRunner(
        store=store, authority=authority, monotonic=monotonic, sleep=lambda _s: None
    )
    summary = runner.run(as_of=_ts("2026-07-03T00:00:00Z"), deadline_seconds=10.0)
    assert summary["status"] == "deadline_exceeded"
    assert summary["created"] == 1
    assert summary["unprocessed"] == 9
    assert clock["t"] == 12.0

    clock["t"] = 0.0
    code = cli_main(
        ["--as-of", "2026-07-03T00:00:00Z"],
        environ=_enabled_env(TRUSTFORGE_DELAYED_OUTCOMES_DEADLINE_SEC="10"),
        authority=authority,
        store=InMemoryOutcomeStore(predictions),
        monotonic=monotonic,
        sleep=lambda _s: None,
    )
    assert code == EXIT_ITEM_FAILURE
    assert json.loads(capsys.readouterr().out)["status"] == "deadline_exceeded"

    with pytest.raises(ValueError, match="hard cap"):
        RetryPolicy(total_budget_seconds=121.0)
    with pytest.raises(DelayedOutcomeRunnerError, match="invalid_configuration"):
        runner.run(as_of=_ts("2026-07-03T00:00:00Z"), deadline_seconds=541.0)


def test_cli_argparse_errors_emit_single_line_json_and_store_unconfigured_exit_code(capsys):
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["--dry-run", "--limit", "not-an-int"], environ=_enabled_env())
    assert exc_info.value.code == EXIT_PRECONDITION_FAILED
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    summary = json.loads(out)
    assert summary["status"] == "invalid_configuration"
    assert summary["reason"] == "invalid_arguments"
    assert summary["dry_run"] is True
    assert "not-an-int" not in out

    calendar = _xnys_calendar()
    authority = InMemoryAuthority({"XYZ": calendar})
    missing_table_conn = _FakePgConn([("FROM trustforge.learning_events AS p", _SqlError("42P01"))])
    code = cli_main(
        ["--as-of", "2026-07-03T00:00:00Z"],
        environ=_enabled_env(),
        authority=authority,
        store=PostgresDelayedOutcomeStore(lambda: missing_table_conn),
    )
    assert code == EXIT_PRECONDITION_FAILED
    assert json.loads(capsys.readouterr().out)["status"] == "store_unconfigured"

    # Missing table surfacing during per-item current_outcome also maps to exit 2.
    item_missing_conn = _FakePgConn([("ORDER BY revision DESC", _SqlError("42501"))])
    code = cli_main(
        ["--as-of", "2026-07-03T00:00:00Z", "--horizon", "T+1"],
        environ=_enabled_env(),
        authority=authority,
        store=_HybridPgStore(lambda: item_missing_conn, [_analysis()]),
    )
    assert code == EXIT_PRECONDITION_FAILED
    assert json.loads(capsys.readouterr().out)["status"] == "store_unconfigured"

    register_market_data_authority("approved-unit-authority", lambda _env: authority)
    try:
        assert resolve_market_data_authority(
            _enabled_env(TRUSTFORGE_MARKET_DATA_AUTHORITY="approved-unit-authority")
        ) is authority
    finally:
        register_market_data_authority("approved-unit-authority", None)
    assert resolve_market_data_authority(
        _enabled_env(TRUSTFORGE_MARKET_DATA_AUTHORITY="approved-unit-authority")
    ) is None


def test_calendar_gap_ignores_historical_unknown_and_latest_official_recovers():
    def make_calendar(jul1_status: str, jul5_status: str) -> VenueCalendar:
        base = _xnys_calendar()
        sessions = []
        for session in base.sessions:
            if session.label == "2026-07-01":
                sessions.append(CalendarSession(
                    "2026-07-01", jul1_status,
                    "2026-07-01T20:00:00Z" if jul1_status == "open" else None,
                ))
            elif session.label == "2026-07-05":
                sessions.append(CalendarSession(
                    "2026-07-05", jul5_status,
                    "2026-07-05T20:00:00Z" if jul5_status == "open" else None,
                ))
            else:
                sessions.append(session)
        return replace(base, sessions=tuple(sessions))

    # Historical unknown Jul 1 cannot be the start for a Jul 2 19:00Z prediction.
    historical_gap = make_calendar("unknown", "open")
    assert historical_gap.resolve(_ts("2026-07-02T19:00:00Z"), 1)[0].label == "2026-07-02"

    # Future unknown Jul 5 blocks T+7 before Jul 5 local date -> NOT_MATURE (no write).
    gap_calendar = make_calendar("open", "unknown")
    analysis = _analysis(available="2026-07-02T19:00:00Z")
    authority = InMemoryAuthority({"XYZ": gap_calendar})
    store = InMemoryOutcomeStore([analysis])
    runner = _runner(store, authority, variant="latest_official")
    early = runner.run(as_of=_ts("2026-07-04T12:00:00Z"), horizons=("T+7",))
    assert early["not_due"] == 1
    assert early["created"] == 0

    # Within the 72h grace window after Jul 5 local midnight -> still pending, no write.
    grace = runner.run(as_of=_ts("2026-07-06T12:00:00Z"), horizons=("T+7",))
    assert grace["created"] == 0
    assert grace["not_due"] == 1

    confirmed = runner.run(as_of=_ts("2026-07-10T12:00:00Z"), horizons=("T+7",))
    assert confirmed["created"] == 1
    v1 = next(iter(store.events.values()))
    assert v1.payload["maturity"] == "unavailable"
    assert v1.payload["reason_code"] == "CALENDAR_GAP"

    # Repaired calendar marks Jul 5 closed -> T+7 target is Jul 14 -> labeled v2 once mature.
    repaired = make_calendar("open", "closed")
    prices_repaired = [
        _price(repaired, "2026-07-02", "100.00000000", "2026-07-02T21:00:00Z"),
        _price(repaired, "2026-07-14", "110.00000000", "2026-07-14T21:00:00Z"),
    ]
    repaired_authority = InMemoryAuthority({"XYZ": repaired}, prices_repaired)
    recovered = _runner(store, repaired_authority, variant="latest_official").run(
        as_of=_ts("2026-07-15T00:00:00Z"), horizons=("T+7",)
    )
    assert recovered["superseded"] == 1
    v2 = max(store.events.values(), key=lambda ev: ev.revision)
    assert v2.revision == 2
    assert v2.payload["maturity"] == "labeled"
    assert v2.payload["target_session"] == "2026-07-14"
    assert v2.payload["supersedes_outcome_id"] == v1.payload["outcome_id"]


def test_authority_validation_unicode_fixture_subclass_and_snapshot_authority():
    class DerivedFixtureRegistry(FixtureAuthorityRegistry):
        pass

    derived = DerivedFixtureRegistry(
        instrument="XYZ", calendar_manifest_digest="sha256:" + "a" * 64, price_records=()
    )
    with pytest.raises(DelayedOutcomeRunnerError) as exc_info:
        validate_production_authority(derived)
    assert exc_info.value.code == "authority_unconfigured"

    calendar = _xnys_calendar()
    analysis = _analysis()
    for bad_kwargs in (
        {"provider": "ｆｉｘｔｕｒｅ-provider"},
        {"provider": "fake-feed"},
        {"dataset": "sandbox-data"},
        {"methodology": "stub-adj"},
        {"methodology": "sample-v1"},
        {"methodology": "ｓｐｌｉｔ－ｖ１"},
        {"methodology": "split_v1"},
    ):
        bad = _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z", **bad_kwargs)
        store = InMemoryOutcomeStore([analysis])
        summary = _runner(store, InMemoryAuthority({"XYZ": calendar}, [bad])).run(
            as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",)
        )
        assert summary["failed"] == 1
        assert store.append_calls == 0

    class _WrongAuthoritySnapshot(InMemoryAuthority):
        def price_snapshot(self, instrument, session_labels, *, as_of):
            snap = super().price_snapshot(instrument, session_labels, as_of=as_of)
            return replace(snap, authority_id="another-authority")

    mismatch_store = InMemoryOutcomeStore([analysis])
    good_prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
    ]
    mismatch = _runner(mismatch_store, _WrongAuthoritySnapshot({"XYZ": calendar}, good_prices)).run(
        as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",)
    )
    assert mismatch["failed"] == 1
    assert mismatch_store.append_calls == 0

    leaky = DelayedOutcomeRunnerError("postgresql://user:secret@host/db")
    assert leaky.code == "unexpected_item_error"
    assert str(leaky) == "unexpected_item_error"


def test_runner_outcome_passes_canonical_and_calibration_dataset_validation():
    calendar = _xnys_calendar()
    analysis = _analysis()
    prices = [
        _price(calendar, "2026-07-01", "100.00000000", "2026-07-01T21:00:00Z"),
        _price(calendar, "2026-07-02", "110.00000000", "2026-07-02T21:00:00Z"),
    ]
    authority = InMemoryAuthority({"XYZ": calendar}, prices)
    store = InMemoryOutcomeStore([analysis])
    _runner(store, authority).run(as_of=_ts("2026-07-03T00:00:00Z"), horizons=("T+1",))
    outcome = next(iter(store.events.values()))

    validate_canonical_delayed_outcome(
        outcome, source_analysis=analysis, trusted_market_data_authority=authority
    )
    with pytest.raises(LearningEventError):
        validate_canonical_delayed_outcome(
            outcome, source_analysis=analysis, trusted_authority_registry=None
        )
    with pytest.raises(LearningEventError):
        validate_canonical_delayed_outcome(
            replace(outcome, payload={**outcome.payload, "return_pct": "99.00000000"}),
            source_analysis=analysis,
            trusted_market_data_authority=authority,
        )

    policy = CalibrationDatasetPolicy(
        dataset_as_of="2026-07-10T00:00:00Z",
        train_end="2026-07-05T00:00:00Z",
        validation_end="2026-07-07T00:00:00Z",
        embargo_seconds=0,
        eligibility_version="elig-v1",
        split_version="split-v2",
        producer_version="producer-v1",
        tenant_id="trustforge",
        market_data_variant="as_first_known",
    )
    manifest = build_confidence_calibration_dataset(
        [analysis], [outcome], policy=policy, trusted_market_data_authority=authority
    )
    assert manifest["row_count"] == 1
    assert manifest["rows"][0]["ground_truth_direction"] == "bullish"
    assert manifest["rows"][0]["outcome_pct"] == "10.00000000"


def test_negative_zero_partial_analysis_session_local_date_and_early_not_due():
    assert _persist_decimal(Decimal("-0.000000001")) == "0.00000000"
    assert _persist_decimal(Decimal("0")) == "0.00000000"

    calendar = _xnys_calendar()
    partial = replace(
        _analysis(),
        payload={**_analysis().payload, "failure": {**_analysis().payload["failure"], "status": "partial"}},
    )
    store = InMemoryOutcomeStore([partial])
    summary = _runner(store, InMemoryAuthority({"XYZ": calendar})).run(
        as_of=_ts("2026-07-03T00:00:00Z")
    )
    assert summary["status"] == "completed"
    assert summary["skipped_ineligible"] == 1
    assert summary["created"] == 0

    with pytest.raises(LearningEventError, match="local date must match session label"):
        VenueCalendar(
            calendar_id="equity:XNYS:official-2026",
            timezone="America/New_York",
            version_available_at="2026-06-01T00:00:00Z",
            continuous_24_7=False,
            prediction_cutoff_minutes=15,
            publication_lag_hours=4,
            sessions=(CalendarSession("2026-07-01", "open", "2026-07-02T05:00:00Z"),),
        )

    authority = InMemoryAuthority({"XYZ": calendar})
    not_due = _runner(InMemoryOutcomeStore([_analysis()]), authority).run(
        as_of=_ts("2026-07-02T12:00:00Z")
    )
    assert not_due["not_due"] == 3
    assert authority.price_calls == 0


def test_learning_events_migration_materials_contract():
    base = ROOT / "docs" / "db-steps" / "gcp-learning-events"
    for name in (
        "pre-check.sql", "migration.sql", "import-verify.sql",
        "data-check.sql", "rollback.sql", "README.md",
    ):
        assert (base / name).is_file(), name
    migration = (base / "migration.sql").read_text(encoding="utf-8")
    assert "PRIMARY KEY" in migration
    assert "UNIQUE (logical_key, revision)" in migration
    assert "idx_learning_events_predictions" in migration
    assert "reject_learning_event_mutation" in migration
    assert "GRANT SELECT, INSERT ON trustforge.learning_events TO trustforge_app_role" in migration
    assert "GRANT SELECT ON trustforge.learning_events TO trustforge_readonly_role" in migration
    assert "UPDATE ON trustforge.learning_events TO trustforge_app_role" not in migration
    rollback = (base / "rollback.sql").read_text(encoding="utf-8")
    assert "ROLLBACK REFUSED" in rollback
