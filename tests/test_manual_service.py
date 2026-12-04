from copy import deepcopy
from datetime import datetime, timezone
import socket

import pytest

from trustforge.manual_service import score_run

NOW = datetime(2026, 12, 2, tzinfo=timezone.utc).timestamp()


def evidence():
    return {"coin": "BTC", "query": "Compare evidence", "claims": [{
        "text": "BTC development activity increased", "document": {
            "kind": "news", "source": "Independent publisher", "text": "Observed activity data",
            "timestamp": "2026-12-01T23:00:00Z", "url": "https://example.com/report"},
        "independent_sources": []}]}


def test_real_kernel_sensitivity_and_no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("manual scoring must not access the network")
    monkeypatch.setattr(socket, "socket", forbidden)
    payload = evidence()
    before = deepcopy(payload)
    baseline = score_run(payload, now=NOW)
    assert payload == before
    assert baseline["persisted"] is False and baseline["llm_used"] is False
    payload["claims"][0]["independent_sources"] = ["Publisher A", "Publisher B"]
    supported = score_run(payload, now=NOW)
    assert supported["claims"][0]["trust"] > baseline["claims"][0]["trust"]
    payload["claims"][0]["document"]["timestamp"] = "2026-11-01T00:00:00Z"
    aged = score_run(payload, now=NOW)
    assert aged["claims"][0]["components"]["recency"] < supported["claims"][0]["components"]["recency"]


@pytest.mark.parametrize("field,value", [("coin", "UNKNOWN"), ("coin", True),
    ("claims", []), ("claims", [{}] * 21), ("query", ""), ("query", "x" * 2001)])
def test_bounds(field, value):
    payload = evidence()
    payload[field] = value
    with pytest.raises(ValueError):
        score_run(payload, now=NOW)


@pytest.mark.parametrize("changes", [
    {"timestamp": "2026-12-01T23:00:00"},
    {"timestamp": "2027-01-01T00:00:00Z"},
    {"url": "javascript:alert(1)"},
    {"url": "https://user:password@example.com/report"},
    {"kind": "invented"}, {"verified_onchain": True}, {"reputation": 1},
])
def test_no_privileged_metadata_or_invalid_evidence(changes):
    payload = evidence()
    payload["claims"][0]["document"].update(changes)
    with pytest.raises(ValueError):
        score_run(payload, now=NOW)


def test_rejects_provider_and_weight_injection():
    payload = evidence()
    payload["provider"] = "bedrock"
    with pytest.raises(ValueError):
        score_run(payload, now=NOW)


def test_same_source_alias_cannot_corroborate_itself():
    payload = evidence()
    payload["claims"][0]["document"]["source"] = "Reuters"
    payload["claims"][0]["independent_sources"] = ["REUTERS", "reuters.com", "https://www.reuters.com/article"]
    result = score_run(payload, now=NOW)
    assert result["claims"][0]["components"]["corroboration"] == 0
    assert result["input"]["claims"][0]["independent_sources"] == []
    assert result["scoring_policy"]["weights"]["src"] == 0.5


def test_evidence_url_domain_cannot_corroborate_itself_under_another_label():
    payload = evidence()
    payload["claims"][0]["document"].update(source="Example publisher", url="https://www.reuters.com/report")
    payload["claims"][0]["independent_sources"] = ["https://reuters.com/another"]
    result = score_run(payload, now=NOW)
    assert result["claims"][0]["components"]["corroboration"] == 0
