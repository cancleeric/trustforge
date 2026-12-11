"""Tests for source_accuracy — per-source accuracy report & Spearman comparison."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from trustforge.trust.source_accuracy import (
    SourceAccuracyReport,
    _spearman_rank_correlation,
    compare_with_reputation,
    evaluate_source_accuracy,
)


def _write_training_file(tmpdir: Path, filename: str, records: list[dict]) -> None:
    """Write a temporary JSONL training file."""
    fp = tmpdir / filename
    with open(fp, "w") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def test_evaluate_source_accuracy_basic():
    """Two sources with known correctness."""
    records = [
        {"date": "2023-01-01", "coin": "BTC", "direction": "偏多", "trust_score": 0.8, "confidence": 0.7, "evidence_count": 3, "sources": ["src_a", "src_b"], "model_id": "test", "generated_at": "2023-01-01T00:00:00Z", "outcome_pct": 5.0, "ground_truth_direction": "bullish", "split": "train"},
        {"date": "2023-01-02", "coin": "BTC", "direction": "中性", "trust_score": 0.5, "confidence": 0.4, "evidence_count": 2, "sources": ["src_a"], "model_id": "test", "generated_at": "2023-01-02T00:00:00Z", "outcome_pct": 1.0, "ground_truth_direction": "neutral", "split": "train"},
        {"date": "2023-01-03", "coin": "BTC", "direction": "bearish", "trust_score": 0.6, "confidence": 0.5, "evidence_count": 2, "sources": ["src_b"], "model_id": "test", "generated_at": "2023-01-03T00:00:00Z", "outcome_pct": -5.0, "ground_truth_direction": "bearish", "split": "train"},
    ]
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_training_file(Path(tmpdir), "BTC.jsonl", records)

        reports = evaluate_source_accuracy(training_dir=tmpdir, n_days=7, threshold=0.03)
        assert len(reports) == 2
        by_src = {r.source: r for r in reports}

        # src_a: [("bullish", "bullish"), ("neutral", "neutral")] → 2/2 correct
        assert by_src["src_a"].total == 2
        assert by_src["src_a"].correct == 2
        assert by_src["src_a"].accuracy == 1.0

        # src_b: [("bullish", "bullish"), ("bearish", "bearish")] → 2/2 correct
        assert by_src["src_b"].total == 2
        assert by_src["src_b"].correct == 2
        assert by_src["src_b"].accuracy == 1.0


def test_evaluate_source_accuracy_chinese_directions():
    """Test normalization of Chinese direction labels."""
    records = [
        {"date": "2023-01-01", "coin": "BTC", "direction": "偏多", "trust_score": 0.8, "confidence": 0.7, "evidence_count": 3, "sources": ["src_a"], "model_id": "test", "generated_at": "2023-01-01T00:00:00Z", "outcome_pct": 5.0, "ground_truth_direction": "bullish", "split": "train"},
        {"date": "2023-01-02", "coin": "BTC", "direction": "中性", "trust_score": 0.5, "confidence": 0.4, "evidence_count": 2, "sources": ["src_a"], "model_id": "test", "generated_at": "2023-01-02T00:00:00Z", "outcome_pct": 1.0, "ground_truth_direction": "neutral", "split": "train"},
        {"date": "2023-01-03", "coin": "BTC", "direction": "不明", "trust_score": 0.4, "confidence": 0.3, "evidence_count": 1, "sources": ["src_a"], "model_id": "test", "generated_at": "2023-01-03T00:00:00Z", "outcome_pct": -1.0, "ground_truth_direction": "bearish", "split": "train"},
    ]
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_training_file(Path(tmpdir), "BTC.jsonl", records)

        reports = evaluate_source_accuracy(training_dir=tmpdir, n_days=7, threshold=0.03)
        by_src = {r.source: r for r in reports}

        # src_a: "偏多"→bullish(correct), "中性"→neutral(correct), "不明"→neutral(incorrect, GT=bearish)
        assert by_src["src_a"].total == 3
        assert by_src["src_a"].correct == 2
        assert by_src["src_a"].accuracy == 2.0 / 3.0
        assert by_src["src_a"].directional == 1  # only "偏多" is directional
        assert by_src["src_a"].directional_accuracy == 1.0  # "偏多" is correct


def test_evaluate_source_accuracy_missing_gt():
    """Records with missing GT and no OHLCV data → skipped."""
    records = [
        {"date": "2023-01-01", "coin": "NOCOIN", "direction": "偏多", "trust_score": 0.8, "confidence": 0.7, "evidence_count": 3, "sources": ["src_a"], "model_id": "test", "generated_at": "2023-01-01T00:00:00Z", "outcome_pct": 5.0, "ground_truth_direction": None, "split": "train"},
    ]
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_training_file(Path(tmpdir), "NOCOIN.jsonl", records)
        # NOCOIN has no real OHLCV data → Phase 1 labeler returns None → record skipped
        reports = evaluate_source_accuracy(training_dir=tmpdir, n_days=7, threshold=0.03)
        # src_a should not appear because GT is None
        assert all(r.source != "src_a" for r in reports)


def test_evaluate_source_accuracy_confusion_matrix():
    """Confusion matrix should be correct."""
    records = [
        {"date": "2023-01-01", "coin": "BTC", "direction": "偏多", "trust_score": 0.8, "confidence": 0.7, "evidence_count": 3, "sources": ["src_a"], "model_id": "test", "generated_at": "2023-01-01T00:00:00Z", "outcome_pct": 5.0, "ground_truth_direction": "bullish", "split": "train"},
        {"date": "2023-01-02", "coin": "BTC", "direction": "偏多", "trust_score": 0.8, "confidence": 0.7, "evidence_count": 3, "sources": ["src_a"], "model_id": "test", "generated_at": "2023-01-02T00:00:00Z", "outcome_pct": -5.0, "ground_truth_direction": "bearish", "split": "train"},
        {"date": "2023-01-03", "coin": "BTC", "direction": "中性", "trust_score": 0.5, "confidence": 0.4, "evidence_count": 2, "sources": ["src_a"], "model_id": "test", "generated_at": "2023-01-03T00:00:00Z", "outcome_pct": 1.0, "ground_truth_direction": "neutral", "split": "train"},
    ]
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_training_file(Path(tmpdir), "BTC.jsonl", records)

        reports = evaluate_source_accuracy(training_dir=tmpdir, n_days=7, threshold=0.03)
        by_src = {r.source: r for r in reports}
        cm = by_src["src_a"].confusion_matrix

        assert cm["bullish"]["bullish"] == 1
        assert cm["bullish"]["bearish"] == 1
        assert cm["neutral"]["neutral"] == 1


def test_spearman_perfect_positive():
    """Perfect positive correlation → 1.0."""
    x = [1.0, 2.0, 3.0, 4.0, 5.0]
    y = [2.0, 4.0, 6.0, 8.0, 10.0]
    rho = _spearman_rank_correlation(x, y)
    assert rho == 1.0


def test_spearman_perfect_negative():
    """Perfect negative correlation → -1.0."""
    x = [1.0, 2.0, 3.0, 4.0, 5.0]
    y = [5.0, 4.0, 3.0, 2.0, 1.0]
    rho = _spearman_rank_correlation(x, y)
    assert rho == -1.0


def test_spearman_zero_variance():
    """All values same → NaN (no variance)."""
    x = [1.0, 1.0, 1.0]
    y = [2.0, 3.0, 4.0]
    rho = _spearman_rank_correlation(x, y)
    import math
    assert math.isnan(rho)


def test_spearman_insufficient_length():
    """Fewer than 2 points → NaN."""
    rho = _spearman_rank_correlation([1.0], [2.0])
    import math
    assert math.isnan(rho)


def test_source_accuracy_report_dataclass():
    """Smoke test for dataclass."""
    report = SourceAccuracyReport(
        source="test",
        total=10,
        directional=5,
        correct=3,
        accuracy=0.3,
        directional_accuracy=0.6,
        confusion_matrix={"bullish": {"bullish": 1, "bearish": 0, "neutral": 0}},
    )
    assert report.source == "test"
    assert report.total == 10


def test_evaluate_source_accuracy_no_sources():
    """Records without sources → empty reports."""
    records = [
        {"date": "2023-01-01", "coin": "BTC", "direction": "偏多", "trust_score": 0.8, "confidence": 0.7, "evidence_count": 3, "sources": [], "model_id": "test", "generated_at": "2023-01-01T00:00:00Z", "outcome_pct": 5.0, "ground_truth_direction": "bullish", "split": "train"},
    ]
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_training_file(Path(tmpdir), "BTC.jsonl", records)

        reports = evaluate_source_accuracy(training_dir=tmpdir, n_days=7, threshold=0.03)
        assert len(reports) == 0


def test_evaluate_source_accuracy_no_gt():
    """All records with invalid GT and unknown coin → empty reports."""
    records = [
        {"date": "2023-01-01", "coin": "NOCOIN", "direction": "偏多", "trust_score": 0.8, "confidence": 0.7, "evidence_count": 3, "sources": ["src_a"], "model_id": "test", "generated_at": "2023-01-01T00:00:00Z", "outcome_pct": 5.0, "ground_truth_direction": None, "split": "train"},
    ]
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_training_file(Path(tmpdir), "NOCOIN.jsonl", records)

        reports = evaluate_source_accuracy(training_dir=tmpdir, n_days=7, threshold=0.03)
        # NOCOIN has no OHLCV data → Phase 1 labeler returns None → record skipped
        assert len(reports) == 0


def _report(source: str, accuracy: float, directional: int = 4) -> SourceAccuracyReport:
    return SourceAccuracyReport(
        source=source,
        total=10,
        directional=directional,
        correct=int(accuracy * 10),
        accuracy=accuracy,
        directional_accuracy=accuracy,
        confusion_matrix={},
    )


def test_compare_with_reputation_empty_training_dir():
    import math

    with tempfile.TemporaryDirectory() as tmpdir:
        result = compare_with_reputation([_report("src_a", 0.9)], training_dir=tmpdir)
    assert result["accuracy_ranks"] == {}
    assert result["reputation_ranks"] == {}
    assert math.isnan(result["spearman_rho"])
    assert result["sources_compared"] == []
    assert result["ds_mode"] is False


def test_compare_with_reputation_fewer_than_three_common_sources():
    import math

    records = [
        {"coin": "btc", "date": "2023-01-01", "direction": "偏多", "sources": ["src_a", "src_b"]},
        {"coin": "eth", "date": "invalid-date", "direction": "中性", "sources": ["src_a", "src_b"]},
    ]
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_training_file(Path(tmpdir), "mixed.jsonl", records)
        reports = [_report("src_a", 0.5, directional=0), _report("src_b", 0.8, directional=3)]
        result = compare_with_reputation(reports, training_dir=tmpdir)

    assert result["ds_mode"] is True
    assert result["sources_compared"] == ["src_a", "src_b"]
    assert result["accuracy_ranks"] == {"src_a": 0.5, "src_b": 0.8}
    assert set(result["reputation_ranks"]) == {"src_a", "src_b"}
    assert math.isnan(result["spearman_rho"])
    assert "Need >=3 common sources" in result["note"]


def test_compare_with_reputation_three_sources_computes_spearman(monkeypatch):
    import math

    records = [
        {"coin": "BTC", "date": "2023-01-01", "direction": "偏多", "sources": ["src_a", "src_b", "src_c"]},
        {"coin": "BTC", "date": "2023-01-02", "direction": "bearish", "sources": ["src_a", "src_b", "src_c"]},
    ]
    reports = [_report("src_a", 0.9), _report("src_b", 0.6), _report("src_c", 0.3)]
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_training_file(Path(tmpdir), "three.jsonl", records)
        # 真實 DS EM（now=0.0 下三來源信譽同值 → 零變異回傳 nan）
        real_result = compare_with_reputation(reports, training_dir=tmpdir)
        assert real_result["ds_mode"] is True
        assert real_result["sources_compared"] == ["src_a", "src_b", "src_c"]
        assert math.isnan(real_result["spearman_rho"])

        # 注入有區別度的信譽分數，驗證 compare_with_reputation 的排序與 rounding
        monkeypatch.setattr(
            "trustforge.trust.source_accuracy._iterate_source_reputation",
            lambda claims, **kwargs: {"src_a": 0.91, "src_b": 0.62, "src_c": 0.33},
        )
        result = compare_with_reputation(reports, training_dir=tmpdir)
        assert result["ds_mode"] is True
        assert result["sources_compared"] == ["src_a", "src_b", "src_c"]
        assert result["accuracy_ranks"] == {"src_a": 0.9, "src_b": 0.6, "src_c": 0.3}
        assert result["reputation_ranks"] == {"src_a": 0.91, "src_b": 0.62, "src_c": 0.33}
        assert result["spearman_rho"] == 1.0

        monkeypatch.setattr(
            "trustforge.trust.source_accuracy._iterate_source_reputation",
            lambda claims, **kwargs: {"src_a": 0.13, "src_b": 0.52, "src_c": 0.94},
        )
        inverted = compare_with_reputation(reports, training_dir=tmpdir)
        assert inverted["spearman_rho"] == -1.0


def test_compare_with_reputation_fractional_spearman_and_ties(monkeypatch):
    # 兩方並列（average rank 2.5）：d2 = 0.5, n = 4 → 1 - 3/60 = 0.95
    assert _spearman_rank_correlation([0.9, 0.8, 0.7, 0.6], [0.9, 0.8, 0.8, 0.5]) == 0.95
    # 三方並列（average rank 3.0）：d2 = 2, n = 5 → 1 - 12/120 = 0.9
    assert _spearman_rank_correlation([0.9, 0.8, 0.8, 0.8, 0.4], [0.9, 0.8, 0.7, 0.6, 0.5]) == 0.9

    sources = ["src_a", "src_b", "src_c", "src_d", "src_e", "src_f"]
    records = [
        {
            "coin": "BTC",
            "date": f"2023-01-0{i}",
            "direction": "偏多",
            "sources": sources,
        }
        for i in range(1, 4)
    ]
    accs = [0.9, 0.8, 0.7, 0.6, 0.5, 0.4]
    reports = [_report(src, acc) for src, acc in zip(sources, accs)]
    # src_a / src_b 並列第一（rank 5.5）：d2 = 0.5, n = 6 → 1 - 3/210 = 69/70 ≈ 0.985714…
    # 實際觸發 compare_with_reputation 的 round(rho, 4) → 0.9857
    rep_map = {"src_a": 0.95, "src_b": 0.95, "src_c": 0.7, "src_d": 0.6, "src_e": 0.5, "src_f": 0.4}
    monkeypatch.setattr(
        "trustforge.trust.source_accuracy._iterate_source_reputation",
        lambda claims, **kwargs: rep_map,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_training_file(Path(tmpdir), "six.jsonl", records)
        result = compare_with_reputation(reports, training_dir=tmpdir)

    assert result["ds_mode"] is True
    assert result["sources_compared"] == sources
    assert result["reputation_ranks"] == rep_map
    assert result["spearman_rho"] == 0.9857
    assert result["spearman_rho"] != 1.0
