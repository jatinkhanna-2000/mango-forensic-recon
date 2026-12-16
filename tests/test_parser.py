"""Parser tests against tests/fixtures/synthetic_tx.json (synthetic, NOT a real transaction)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from src.analyze_timeline import (
    mango_instructions,
    select_rows,
    summarize_by_owner,
    write_duckdb,
)
from src.fetch_tx import (
    USDC_MINT,
    TransactionNotFound,
    dedupe,
    load_json,
    parse_block_time,
    parse_transaction,
    read_signatures,
    save_json,
)

FIXTURE = Path(__file__).parent / "fixtures" / "synthetic_tx.json"
SIG = "FIXTURE_SIGNATURE_NOT_REAL"


@pytest.fixture()
def result() -> dict:
    return json.loads(FIXTURE.read_text())


def test_block_time_is_utc_iso() -> None:
    assert parse_block_time(1665527400) == "2022-10-11T22:30:00+00:00"
    assert parse_block_time(None) is None
    assert datetime.fromisoformat(parse_block_time(1665527400)).tzinfo == timezone.utc


def test_usdc_deltas(result: dict) -> None:
    tx = parse_transaction(SIG, result)
    usdc = {r.owner: r for r in tx.deltas if r.mint == USDC_MINT}
    assert usdc["OwnerA"].delta_raw == -2_500_000_000
    assert usdc["OwnerA"].delta_ui == "-2500"
    assert usdc["OwnerC"].pre_raw == 0 and usdc["OwnerC"].delta_ui == "2500"  # account created in tx
    assert "OwnerB" not in usdc  # unchanged balance dropped
    assert sum(r.delta_raw for r in usdc.values()) == 0  # conservation inside this fixture


def test_non_usdc_decimals_and_loaded_address(result: dict) -> None:
    tx = parse_transaction(SIG, result)
    other = [r for r in tx.deltas if r.mint == "OtherMint111"]
    assert len(other) == 1
    assert other[0].delta_ui == "1.5"  # 9 decimals
    assert other[0].token_account == "FixtureLoadedAcct1111111111111111111111111"  # v0 loaded index
    assert tx.block_time_utc == "2022-10-11T22:30:00+00:00"


def test_closed_account_counts_as_zero_post(result: dict) -> None:
    result["meta"]["postTokenBalances"] = [b for b in result["meta"]["postTokenBalances"] if b["owner"] != "OwnerA"]
    tx = parse_transaction(SIG, result)
    a = next(r for r in tx.deltas if r.owner == "OwnerA")
    assert (a.pre_raw, a.post_raw, a.delta_raw) == (5_000_000_000, 0, -5_000_000_000)


def test_program_logs_only_program_log_lines(result: dict) -> None:
    tx = parse_transaction(SIG, result)
    assert tx.program_logs == ["Program log: Mango: Deposit", "Program log: mango-log"]
    assert mango_instructions(tx) == ["Deposit"]


def test_failed_tx_flagged(result: dict) -> None:
    result["meta"]["err"] = {"InstructionError": [0, {"Custom": 6}]}
    tx = parse_transaction(SIG, result)
    assert tx.success is False and tx.err is not None
    assert all(not r.success for r in tx.deltas)


def test_missing_tx_raises() -> None:
    with pytest.raises(TransactionNotFound):
        parse_transaction(SIG, None)


def test_owner_summary_and_window(result: dict) -> None:
    tx = parse_transaction(SIG, result)
    rows = select_rows([tx], USDC_MINT, None, None)
    s = {x.owner: x for x in summarize_by_owner(rows)}
    assert s["OwnerA"].outflow == Decimal(2500) and s["OwnerA"].net == Decimal(-2500)
    assert s["OwnerC"].inflow == Decimal(2500)
    lo = datetime(2022, 10, 11, 22, 31, tzinfo=timezone.utc)
    assert select_rows([tx], USDC_MINT, lo, None) == []  # tx at 22:30 is before window start


def test_json_roundtrip_and_duckdb(result: dict, tmp_path: Path) -> None:
    tx = parse_transaction(SIG, result)
    p = tmp_path / "rows.json"
    save_json([tx], p, "test://rpc")
    assert load_json(p) == [tx]
    duckdb = pytest.importorskip("duckdb")
    db = tmp_path / "t.duckdb"
    assert write_duckdb([tx], db) == len(tx.deltas)
    con = duckdb.connect(str(db))
    net = con.execute(
        "SELECT owner, sum(delta_ui) FROM tx_timeline WHERE mint = ? GROUP BY owner ORDER BY owner", [USDC_MINT]
    ).fetchall()
    assert net == [("OwnerA", Decimal(-2500)), ("OwnerC", Decimal(2500))]
    con.close()


def test_read_signatures_ignores_comments(tmp_path: Path) -> None:
    f = tmp_path / "s.txt"
    f.write_text("# header\n\nabc  # trailing\nabc\ndef\n")
    assert dedupe(read_signatures(f)) == ["abc", "def"]
