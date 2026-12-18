"""H08 evidence retrieval and durable atomic evidence tests.

Evidence must be independently checkable: raw payloads and their SHA-256
are persisted byte-identically, and any evidence response missing audit
records or trade events fails loudly instead of synthesizing an empty
success.
"""

import hashlib
import json
from pathlib import Path

import pytest

from workbench_action.hermass import (
    DataVersionUnavailable,
    EvidenceResult,
    HermassConnector,
    HermassError,
    HermassHttpError,
    HermassIncompleteResponseError,
    write_json_atomic,
)
from fakes.hermass_api import TEMPLATES_PATH, FakeHermassApi

FROZEN_MA_SAMPLE = "MA5上穿MA20买入，跌破MA10卖出，止损8%"


@pytest.fixture()
def fake_api():
    with FakeHermassApi() as api:
        yield api


@pytest.fixture()
def connector(fake_api):
    return HermassConnector(fake_api.base_url, timeout_s=5)


@pytest.fixture()
def logged_in(connector):
    connector.login_with_invite(FakeHermassApi.INVITE_TOKEN,
                                next_path=TEMPLATES_PATH)
    return connector


@pytest.fixture()
def backtest(fake_api, logged_in):
    compiled = logged_in.compile_strategy(FROZEN_MA_SAMPLE)
    return logged_in.backtest_strategy(compiled)


# -- H08 evidence retrieval ---------------------------------------------------


def test_read_evidence_returns_audit_and_trade_events_for_trace(backtest,
                                                                logged_in):
    evidence = logged_in.read_evidence(backtest.trace_id)
    assert isinstance(evidence, EvidenceResult)
    assert evidence.trace_id == backtest.trace_id
    assert evidence.audit_record_count == 2
    assert evidence.trade_count == 2
    assert "audit" in evidence.entry_kinds
    assert "trade" in evidence.entry_kinds
    assert all(entry["payload"]["trace_id"] == backtest.trace_id
               for entry in evidence.entries)
    assert evidence.raw["trace_id"] == backtest.trace_id


def test_evidence_404_is_not_an_empty_success(fake_api, logged_in):
    with pytest.raises(HermassHttpError) as err:
        logged_in.read_evidence("trace-does-not-exist")
    assert err.value.code == "ERR_HERMASS_HTTP"


def test_evidence_without_trade_events_is_incomplete(fake_api, logged_in):
    fake_api.evidence_without_trades = True
    compiled = logged_in.compile_strategy(FROZEN_MA_SAMPLE)
    backtest = logged_in.backtest_strategy(compiled)
    with pytest.raises(HermassIncompleteResponseError) as err:
        logged_in.read_evidence(backtest.trace_id)
    assert err.value.code == "ERR_HERMASS_INCOMPLETE"


def test_evidence_requires_authentication(fake_api, connector):
    with pytest.raises(HermassError) as err:
        connector.read_evidence("trace-any")
    assert err.value.code == "ERR_HERMASS_FORBIDDEN"


# -- durable atomic evidence ----------------------------------------------------


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def test_write_json_atomic_returns_sha256_and_preserves_bytes(tmp_path):
    value = {"b": [2, {"x": 1}], "a": "冻结样例", "c": None}
    path = tmp_path / "evidence" / "run.json"
    digest = write_json_atomic(path, value)
    raw = path.read_bytes()
    assert digest == sha256_bytes(raw)
    assert digest == sha256_bytes(canonical_bytes(value))
    assert json.loads(raw.decode("utf-8")) == value
    assert [p.name for p in tmp_path.rglob("*") if p.is_file()] == ["run.json"]


def test_write_json_atomic_is_key_order_independent(tmp_path):
    left = tmp_path / "left.json"
    right = tmp_path / "right.json"
    digest_left = write_json_atomic(left, {"b": 1, "a": 2})
    digest_right = write_json_atomic(right, {"a": 2, "b": 1})
    assert digest_left == digest_right
    assert left.read_bytes() == right.read_bytes()


def test_write_json_atomic_replaces_existing_file(tmp_path):
    path = tmp_path / "evidence.json"
    path.write_bytes(b"stale-content")
    digest = write_json_atomic(path, {"ok": True})
    raw = path.read_bytes()
    assert digest == sha256_bytes(raw)
    assert json.loads(raw.decode("utf-8")) == {"ok": True}


def test_write_json_atomic_rejects_nan_without_partial_file(tmp_path):
    path = tmp_path / "bad.json"
    with pytest.raises(ValueError):
        write_json_atomic(path, {"value": float("nan")})
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_write_json_atomic_rejects_non_mapping(tmp_path):
    path = tmp_path / "list.json"
    with pytest.raises(TypeError):
        write_json_atomic(path, [1, 2, 3])
    assert not path.exists()


# -- raw evidence durability end to end ------------------------------------------


def test_raw_evidence_is_durable_and_independently_checkable(backtest,
                                                             logged_in,
                                                             tmp_path):
    evidence = logged_in.read_evidence(backtest.trace_id)
    path = Path(tmp_path) / f"{backtest.trace_id}.evidence.json"
    digest = write_json_atomic(path, evidence.raw)
    raw = path.read_bytes()
    assert digest == sha256_bytes(raw)
    assert json.loads(raw.decode("utf-8")) == dict(evidence.raw)
    assert json.loads(raw.decode("utf-8"))["trace_id"] == backtest.trace_id


def test_stub_evidence_chain_stops_at_data_version(fake_api, logged_in):
    fake_api.backtest_data_version = "light_stub"
    compiled = logged_in.compile_strategy(FROZEN_MA_SAMPLE)
    with pytest.raises(DataVersionUnavailable):
        logged_in.backtest_strategy(compiled)
