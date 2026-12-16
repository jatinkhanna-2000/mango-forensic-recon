"""Chronological summary of token inflows/outflows per owner from extracted tx JSON.

Usage:
    python -m src.analyze_timeline [--in data/tx_rows.json] [--db data/mango.duckdb]
                                   [--mint EPjF...|all] [--start ISO] [--end ISO]
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from src.fetch_tx import (
    DEFAULT_OUT,
    USDC_MINT,
    ParsedTx,
    TokenDeltaRow,
    flatten_rows,
    load_json,
)

MANGO_LOG_PREFIX = "Program log: Mango: "


@dataclass(frozen=True)
class OwnerSummary:
    owner: str
    inflow: Decimal
    outflow: Decimal  # reported as a positive magnitude
    net: Decimal
    first_utc: str | None
    last_utc: str | None
    tx_count: int


def parse_utc(text: str) -> datetime:
    """ISO-8601 -> aware UTC datetime. Naive input is interpreted as UTC."""
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def mango_instructions(tx: ParsedTx) -> list[str]:
    """Instruction names from `Program log: Mango: <Name>` lines (e.g. Deposit, SettlePnl)."""
    return [
        line[len(MANGO_LOG_PREFIX):].split(" ", 1)[0]
        for line in tx.program_logs
        if line.startswith(MANGO_LOG_PREFIX)
    ]


def select_rows(
    txs: Sequence[ParsedTx], mint: str | None, start: datetime | None, end: datetime | None
) -> list[TokenDeltaRow]:
    out: list[TokenDeltaRow] = []
    for r in flatten_rows(txs):
        if mint and r.mint != mint:
            continue
        if r.block_time_utc is not None:
            t = parse_utc(r.block_time_utc)
            if (start and t < start) or (end and t > end):
                continue
        out.append(r)
    return sorted(out, key=lambda r: (r.slot, r.signature, r.account_index))


def summarize_by_owner(rows: Sequence[TokenDeltaRow]) -> list[OwnerSummary]:
    """Per-owner inflow/outflow/net. Owner falls back to token account when absent."""
    acc: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"in": Decimal(0), "out": Decimal(0), "first": None, "last": None, "sigs": set()}
    )
    for r in rows:
        key = r.owner or f"token_account:{r.token_account}"
        d, a = Decimal(r.delta_ui), acc[key]
        if d > 0:
            a["in"] += d
        else:
            a["out"] += -d
        a["sigs"].add(r.signature)
        if r.block_time_utc:
            a["first"] = min(filter(None, [a["first"], r.block_time_utc]))
            a["last"] = max(filter(None, [a["last"], r.block_time_utc]))
    out = [
        OwnerSummary(k, v["in"], v["out"], v["in"] - v["out"], v["first"], v["last"], len(v["sigs"]))
        for k, v in acc.items()
    ]
    return sorted(out, key=lambda s: (s.net, s.owner))


def write_duckdb(txs: Sequence[ParsedTx], path: Path) -> int:
    """(Re)create table tx_timeline with one row per token-balance change. Returns row count."""
    try:
        import duckdb
    except ImportError as exc:  # pragma: no cover
        raise SystemExit("duckdb not installed: pip install duckdb") from exc

    path.parent.mkdir(parents=True, exist_ok=True)
    rows = flatten_rows(txs)
    con = duckdb.connect(str(path))
    try:
        con.execute("DROP TABLE IF EXISTS tx_timeline")
        con.execute(
            """
            CREATE TABLE tx_timeline (
                signature VARCHAR, slot BIGINT, block_time_utc TIMESTAMP, success BOOLEAN,
                account_index INTEGER, token_account VARCHAR, owner VARCHAR, mint VARCHAR,
                decimals INTEGER, pre_raw HUGEINT, post_raw HUGEINT, delta_raw HUGEINT,
                delta_ui DECIMAL(38, 12)
            )
            """
        )
        if rows:
            con.executemany(
                "INSERT INTO tx_timeline VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        r.signature, r.slot,
                        parse_utc(r.block_time_utc).replace(tzinfo=None) if r.block_time_utc else None,
                        r.success, r.account_index, r.token_account, r.owner, r.mint, r.decimals,
                        r.pre_raw, r.post_raw, r.delta_raw, Decimal(r.delta_ui),
                    )
                    for r in rows
                ],
            )
    finally:
        con.close()
    return len(rows)


def render(txs: Sequence[ParsedTx], rows: Sequence[TokenDeltaRow], mint_label: str) -> str:
    lines: list[str] = []
    by_sig: dict[str, list[TokenDeltaRow]] = defaultdict(list)
    for r in rows:
        by_sig[r.signature].append(r)
    meta = {t.signature: t for t in txs}

    lines.append(f"== Chronological ({mint_label}) ==")
    ordered = sorted(by_sig, key=lambda s: (meta[s].slot, s))
    for sig in ordered:
        tx = meta[sig]
        ix = ",".join(mango_instructions(tx)) or "-"
        status = "ok" if tx.success else "FAILED"
        lines.append(f"{tx.block_time_utc or 'unknown-time'}  slot={tx.slot}  {sig[:12]}...  {status}  mango=[{ix}]")
        for r in by_sig[sig]:
            who = (r.owner or f"acct:{r.token_account}")
            lines.append(f"    {Decimal(r.delta_ui):>+22,.6f}  {who}")
    if not ordered:
        lines.append("(no matching token balance changes)")

    lines.append("")
    lines.append(f"== Per owner ({mint_label}) : inflow / outflow / net ==")
    for s in summarize_by_owner(rows):
        lines.append(
            f"{s.owner}\n    in={s.inflow:,.6f}  out={s.outflow:,.6f}  net={s.net:+,.6f}  "
            f"txs={s.tx_count}  first={s.first_utc}  last={s.last_utc}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="inp", type=Path, default=DEFAULT_OUT, help="JSON from fetch_tx")
    ap.add_argument("--db", type=Path, default=Path("data/mango.duckdb"), help="DuckDB file for tx_timeline")
    ap.add_argument("--no-db", action="store_true", help="skip DuckDB write")
    ap.add_argument("--mint", default=USDC_MINT, help="token mint to summarize, or 'all' (default: USDC)")
    ap.add_argument("--start", help="UTC lower bound, e.g. 2022-10-11T22:00:00")
    ap.add_argument("--end", help="UTC upper bound, e.g. 2022-10-11T22:55:00")
    args = ap.parse_args(argv)

    if not args.inp.exists():
        print(f"{args.inp} not found. Run `python -m src.fetch_tx ...` first "
              "(see data/sample_signatures.txt for how to get real signatures).", file=sys.stderr)
        return 2
    txs = load_json(args.inp)

    if not args.no_db:
        try:
            n = write_duckdb(txs, args.db)
            print(f"tx_timeline: {n} rows -> {args.db}\n", file=sys.stderr)
        except SystemExit as exc:
            print(f"(skipping DuckDB: {exc})\n", file=sys.stderr)

    mint = None if args.mint == "all" else args.mint
    rows = select_rows(
        txs, mint,
        parse_utc(args.start) if args.start else None,
        parse_utc(args.end) if args.end else None,
    )
    label = "all mints" if mint is None else ("USDC" if mint == USDC_MINT else mint)
    print(render(txs, rows, label))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
