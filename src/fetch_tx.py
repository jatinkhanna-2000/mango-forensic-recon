"""Fetch Solana transactions via JSON-RPC and extract token balance deltas + program logs.

Usage:
    python -m src.fetch_tx SIG [SIG ...] [--file data/sample_signatures.txt]
                           [--out data/tx_rows.json] [--duckdb data/mango.duckdb]

Stdlib only (DuckDB is optional and only used for --duckdb).
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

RPC_URL = "https://api.mainnet-beta.solana.com"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
MANGO_V3_PROGRAM = "mv3ekLzLbnVPNxjSKvqBpU3ZeZXPQdEC3bp5MDEBG68"
DEFAULT_SIGNATURES_FILE = Path("data/sample_signatures.txt")
DEFAULT_OUT = Path("data/tx_rows.json")
SCHEMA_VERSION = 1

# JSON-RPC error codes worth retrying (node behind / unhealthy / rate limited).
_RETRYABLE_RPC_CODES = {-32005, -32004, -32009, -32014}
_RETRYABLE_HTTP = {408, 425, 429, 500, 502, 503, 504}


class RpcError(RuntimeError):
    """Non-retryable (or retries exhausted) RPC failure."""


class TransactionNotFound(RpcError):
    """getTransaction returned null (pruned, wrong cluster, or not yet finalized)."""


@dataclass(frozen=True)
class TokenDeltaRow:
    """One token-account balance change inside one transaction."""

    signature: str
    slot: int
    block_time_utc: str | None  # ISO-8601, UTC, e.g. "2022-10-11T22:25:35+00:00"
    success: bool
    account_index: int
    token_account: str | None
    owner: str | None
    mint: str
    decimals: int
    pre_raw: int
    post_raw: int
    delta_raw: int
    delta_ui: str  # exact decimal string (no float rounding)


@dataclass(frozen=True)
class ParsedTx:
    signature: str
    slot: int
    block_time_utc: str | None
    success: bool
    err: str | None
    fee_lamports: int
    deltas: list[TokenDeltaRow] = field(default_factory=list)
    program_logs: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- parsing


def parse_block_time(block_time: int | None) -> str | None:
    """Unix seconds -> ISO-8601 UTC string; None stays None."""
    if block_time is None:
        return None
    return datetime.fromtimestamp(int(block_time), tz=timezone.utc).isoformat()


def _account_keys(result: dict[str, Any]) -> list[str]:
    """Full account key list, including v0 address-table-lookup accounts."""
    message = result.get("transaction", {}).get("message", {})
    keys: list[str] = []
    for k in message.get("accountKeys", []):
        keys.append(k["pubkey"] if isinstance(k, dict) else str(k))
    loaded = (result.get("meta") or {}).get("loadedAddresses") or {}
    keys.extend(loaded.get("writable", []))
    keys.extend(loaded.get("readonly", []))
    return keys


def _balance_map(entries: Iterable[dict[str, Any]] | None) -> dict[int, dict[str, Any]]:
    return {int(e["accountIndex"]): e for e in (entries or [])}


def compute_token_deltas(signature: str, result: dict[str, Any]) -> list[TokenDeltaRow]:
    """Diff pre/post token balances per token account.

    A token account missing from `preTokenBalances` (created in this tx) has pre = 0;
    one missing from `postTokenBalances` (closed) has post = 0. Zero deltas are dropped.
    """
    meta = result.get("meta") or {}
    pre = _balance_map(meta.get("preTokenBalances"))
    post = _balance_map(meta.get("postTokenBalances"))
    keys = _account_keys(result)
    slot = int(result["slot"])
    when = parse_block_time(result.get("blockTime"))
    success = meta.get("err") is None

    rows: list[TokenDeltaRow] = []
    for idx in sorted(set(pre) | set(post)):
        p, q = pre.get(idx), post.get(idx)
        ref = q or p
        assert ref is not None
        decimals = int(ref["uiTokenAmount"]["decimals"])
        pre_raw = int(p["uiTokenAmount"]["amount"]) if p else 0
        post_raw = int(q["uiTokenAmount"]["amount"]) if q else 0
        delta = post_raw - pre_raw
        if delta == 0:
            continue
        rows.append(
            TokenDeltaRow(
                signature=signature,
                slot=slot,
                block_time_utc=when,
                success=success,
                account_index=idx,
                token_account=keys[idx] if idx < len(keys) else None,
                owner=ref.get("owner"),
                mint=ref["mint"],
                decimals=decimals,
                pre_raw=pre_raw,
                post_raw=post_raw,
                delta_raw=delta,
                delta_ui=format(Decimal(delta).scaleb(-decimals).normalize(), "f"),
            )
        )
    return rows


def extract_program_logs(result: dict[str, Any]) -> list[str]:
    """Only the `Program log:` lines (not `Program <id> invoke/consumed/success`)."""
    logs = (result.get("meta") or {}).get("logMessages") or []
    return [line for line in logs if line.startswith("Program log:")]


def parse_transaction(signature: str, result: dict[str, Any] | None) -> ParsedTx:
    if result is None:
        raise TransactionNotFound(signature)
    meta = result.get("meta") or {}
    err = meta.get("err")
    return ParsedTx(
        signature=signature,
        slot=int(result["slot"]),
        block_time_utc=parse_block_time(result.get("blockTime")),
        success=err is None,
        err=None if err is None else json.dumps(err, sort_keys=True),
        fee_lamports=int(meta.get("fee", 0)),
        deltas=compute_token_deltas(signature, result),
        program_logs=extract_program_logs(result),
    )


# --------------------------------------------------------------------------- RPC


def rpc_call(
    method: str,
    params: list[Any],
    url: str = RPC_URL,
    *,
    max_retries: int = 6,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    timeout: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """JSON-RPC POST with exponential backoff (+ small jitter) on 429/5xx/timeouts."""
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "mango-forensic-recon/0.1"}
    last: str = ""
    for attempt in range(max_retries + 1):
        delay = min(max_delay, base_delay * (2**attempt)) + random.uniform(0, 0.25)
        try:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.load(resp)
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
            if exc.code not in _RETRYABLE_HTTP:
                raise RpcError(f"{method}: {last}") from exc
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            if retry_after and retry_after.isdigit():
                delay = max(delay, float(retry_after))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        else:
            err = body.get("error")
            if err is None:
                return body.get("result")
            last = f"RPC error {err.get('code')}: {err.get('message')}"
            if err.get("code") not in _RETRYABLE_RPC_CODES:
                raise RpcError(f"{method}: {last}")
        if attempt < max_retries:
            print(f"  retry {attempt + 1}/{max_retries} in {delay:.1f}s ({last})", file=sys.stderr)
            sleep(delay)
    raise RpcError(f"{method}: gave up after {max_retries} retries ({last})")


def get_transaction(signature: str, url: str = RPC_URL, **kwargs: Any) -> dict[str, Any] | None:
    result: dict[str, Any] | None = rpc_call(
        "getTransaction",
        [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "finalized"}],
        url,
        **kwargs,
    )
    return result


# --------------------------------------------------------------------------- IO helpers


def read_signatures(path: Path) -> list[str]:
    """One signature per line; blank lines and '#' comments ignored."""
    sigs: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            sigs.append(line)
    return sigs


def dedupe(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def flatten_rows(txs: Sequence[ParsedTx]) -> list[TokenDeltaRow]:
    return [row for tx in txs for row in tx.deltas]


def save_json(txs: Sequence[ParsedTx], path: Path, rpc_url: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"schema": SCHEMA_VERSION, "rpc_url": rpc_url, "transactions": [asdict(t) for t in txs]}
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_json(path: Path) -> list[ParsedTx]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("schema") != SCHEMA_VERSION:
        raise ValueError(f"{path}: unsupported schema {doc.get('schema')!r}")
    out: list[ParsedTx] = []
    for t in doc["transactions"]:
        deltas = [TokenDeltaRow(**d) for d in t.pop("deltas")]
        out.append(ParsedTx(deltas=deltas, **t))
    return out


NO_SIGNATURES_HELP = """\
No transaction signatures supplied.

This repo ships no exploit signatures on purpose. To get real ones:
  1. Run sql/mango_exploit_window.sql on Dune (Solana engine) and copy values from the `tx_id` column,
     or browse program {program} on Solscan, filtered to 2022-10-11 22:00-22:55 UTC.
  2. Paste 2-3 of them into {file} (one per line), then run:
         python -m src.fetch_tx --file {file}
     or pass them directly:
         python -m src.fetch_tx <SIGNATURE> [<SIGNATURE> ...]
"""


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("signatures", nargs="*", help="Solana transaction signatures")
    ap.add_argument("--file", type=Path, default=None, help=f"text file of signatures (default: {DEFAULT_SIGNATURES_FILE} if no args)")
    ap.add_argument("--rpc-url", default=RPC_URL, help="RPC endpoint (use an archival provider if the public one has pruned history)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="JSON output path")
    ap.add_argument("--duckdb", type=Path, default=None, help="optional: also write DuckDB table tx_timeline here")
    ap.add_argument("--delay", type=float, default=0.25, help="seconds between requests")
    ap.add_argument("--max-retries", type=int, default=6)
    args = ap.parse_args(argv)

    sigs = list(args.signatures)
    file = args.file or (DEFAULT_SIGNATURES_FILE if not sigs else None)
    if file is not None:
        if not file.exists():
            print(f"signature file not found: {file}", file=sys.stderr)
            return 2
        sigs += read_signatures(file)
    sigs = dedupe(sigs)
    if not sigs:
        print(NO_SIGNATURES_HELP.format(program=MANGO_V3_PROGRAM, file=DEFAULT_SIGNATURES_FILE), file=sys.stderr)
        return 2

    txs: list[ParsedTx] = []
    failures = 0
    for i, sig in enumerate(sigs):
        if i:
            time.sleep(args.delay)
        print(f"[{i + 1}/{len(sigs)}] {sig[:16]}...", file=sys.stderr)
        try:
            txs.append(parse_transaction(sig, get_transaction(sig, args.rpc_url, max_retries=args.max_retries)))
        except TransactionNotFound:
            failures += 1
            print("  not found (pruned history on this RPC, or wrong signature)", file=sys.stderr)
        except RpcError as exc:
            failures += 1
            print(f"  failed: {exc}", file=sys.stderr)

    if not txs:
        print("no transactions fetched", file=sys.stderr)
        return 1
    save_json(txs, args.out, args.rpc_url)
    n_rows = len(flatten_rows(txs))
    print(f"wrote {len(txs)} tx / {n_rows} token-delta rows -> {args.out}", file=sys.stderr)

    if args.duckdb:
        from src.analyze_timeline import write_duckdb

        write_duckdb(txs, args.duckdb)
        print(f"wrote tx_timeline -> {args.duckdb}", file=sys.stderr)
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
