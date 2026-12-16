# mango-forensic-recon

Reproducible forensic reconstruction of the **2022-10-11 Mango Markets v3 exploit** on Solana.

- Program: `mv3ekLzLbnVPNxjSKvqBpU3ZeZXPQdEC3bp5MDEBG68` (Mango v3)
- Window: `2022-10-11 22:00:00` → `22:55:00` UTC
- USDC mint: `EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v`

This repo ships **no exploit transaction signatures and no results**. You pull signatures from chain data
yourself (Dune/Solscan), fetch the transactions from RPC, and the tooling computes balance deltas
and a timeline. Everything it prints is derived from data you fetched.

> Scope: technical reconstruction only, not a legal finding. Public accounts of who did what and
> which account played which role differ between write-ups (see [Caveats](#caveats)); verify against the chain.

## Layout

```
sql/mango_exploit_window.sql   Dune SQL (Trino): Mango txs in the window + net USDC per owner
src/fetch_tx.py                RPC getTransaction -> token balance deltas + `Program log:` lines
src/analyze_timeline.py        JSON -> DuckDB table tx_timeline + chronological in/out/net summary
tests/test_parser.py           Unit tests (synthetic fixture, clearly labelled, not a real tx)
data/sample_signatures.txt     Paste real signatures here
```

## Reproduce locally

Python 3.10+. Parser and CLI are stdlib-only; DuckDB is optional.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 1. Get signatures: run sql/mango_exploit_window.sql on Dune (Solana engine),
#    copy 2-3 `tx_id` values into data/sample_signatures.txt (one per line).

# 2. Fetch + parse (writes data/tx_rows.json; optional DuckDB export)
python -m src.fetch_tx --file data/sample_signatures.txt --duckdb data/mango.duckdb
#    or pass signatures directly:
python -m src.fetch_tx <SIG1> <SIG2> <SIG3>

# 3. Timeline: inflows / outflows / net USDC per owner (also (re)builds tx_timeline in DuckDB)
python -m src.analyze_timeline --start 2022-10-11T22:00:00 --end 2022-10-11T22:55:00
python -m src.analyze_timeline --mint all          # every mint, not just USDC

# 4. Tests
pytest
```

If `sample_signatures.txt` has no signatures, `fetch_tx` prints instructions and exits with code 2.
Query `tx_timeline` directly with DuckDB for anything else:

```sql
SELECT owner, sum(delta_ui) AS net_usdc FROM tx_timeline
WHERE mint = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v' AND success GROUP BY owner ORDER BY net_usdc;
```

Notes on the fetcher:

- Uses `getTransaction` with `jsonParsed`, `maxSupportedTransactionVersion: 0`, `finalized`.
- Retries with exponential backoff + jitter on HTTP 429/5xx, timeouts and node-behind RPC errors; honours `Retry-After`.
- The public endpoint may rate-limit hard or return `null` for old transactions. Use `--rpc-url` with an archival provider if so.
- `delta_ui` is an exact decimal string (no float rounding); raw integer amounts are kept alongside.
- Failed transactions are kept (`success=false`) but have no balance effect.
- `sql/mango_exploit_window.sql` was syntax-checked as Trino SQL but **not executed on Dune** by the author of this scaffold; column names follow Dune's `solana.instruction_calls` and `solana.account_activity` docs. Adjust if the schema has changed.

## 5-step reconstruction methodology

1. **Funding.** Trace USDC into the accounts that later trade. From `tx_timeline`/Dune: first-seen time of each
   wallet, source of its USDC and SOL (centralized-exchange withdrawal vs. other wallet), and the
   Mango `Deposit` instructions that move USDC into MangoAccounts. Output: which accounts are
   funded from the same source within minutes of each other, and with how much margin.
2. **Perp cross-trade.** In the Mango v3 logs (`Program log: Mango: PlacePerpOrder2`, `ConsumeEvents`, fills on the MNGO-PERP
   market) find a resting sell from one MangoAccount filled by a buy from another. Compare the size to
   the market's normal volume and the open interest before the trade; the two legs net to zero for the entity
   but each is individually large. Fills settle through the event queue, so use `ConsumeEvents`/`SettlePnl`
   transactions to date when the position became visible in account state.
3. **Spot book sweep.** Identify the venues that feed the price and what was bought: on-chain
   (Serum MNGO/USDC market, Raydium/Jupiter routes, visible in token deltas and DEX program logs) and
   off-chain (centralized venues referenced by public filings and write-ups, reconstructed from vendor
   data below). Per venue: notional spent, quantity filled, first/last price, depth consumed per level.
4. **Oracle and cross-margin math.** Rebuild the price the program saw, then recompute account health.
   In the Mango v3 source (tag `v3.6.2`, `program/src/state.rs`), health is
   `quote + Σ_markets (base_value × weight + quote_position)` using the **liability weight when base < 0 and the asset weight otherwise**, with
   `init` weights for borrowing/withdrawing and `maint` weights for liquidation. Perp unrealized PnL is
   included through `base × oracle_price`, so a long perp marked at a manipulated price raises init health
   one-for-one (times the weight), and `withdraw` only requires `init_health >= 0` afterwards.
   Reproduce: (a) oracle price series for the minutes in the window (price cache / oracle account history), (b) perp
   position and entry price from step 2, (c) weights from the group's on-chain config at that slot,
   (d) maximum withdrawable per token = init health ÷ (liability weight × price). Compare that bound with actual withdrawals;
   the remainder, if any, is what the model misses (stale cache, other positions).
5. **Real-time detection checklist.** See [below](#real-time-manipulation-detection-checklist).

## Where historical order-book data comes from

| Need | Source | Notes |
|---|---|---|
| FTX spot/perp books and trades | **Tardis.dev** | Docs state FTX data from 2019-08-01 to 2022-11-13 (tick-level books, trades). Paid/API-key for most days. |
| Serum DEX books and trades | **Tardis.dev** | Docs state coverage 2021-06-23 to 2022-11-13. |
| Mango v3 perp books/trades as exposed by Mango's market-data feed | **Tardis.dev** | Docs state `mango` coverage 2022-01-19 to 2022-10-14, which includes 2022-10-11. Check the coverage page for MNGO-PERP on the day. |
| AscendEX books and trades | **Tardis.dev**; **Kaiko**/**Amberdata** as commercial alternatives | Tardis lists AscendEX from 2021-03-28. Kaiko and Amberdata coverage for FTX/AscendEX on this date was **not verified here**; confirm symbol and date coverage with the vendor before buying. |
| On-chain Serum / Mango v3 CLOB, independent of any vendor | Solana archive RPC / Dune / Flipside | Reconstruct the book by replaying instructions (`PlacePerpOrder*`, `CancelPerpOrder*`, `ConsumeEvents`) and event-queue fills for the market accounts: MNGO-PERP market `4nfmQP3KmUqEJ6qJLsS3offKgE96YUB4Rp7UQvm2Fbi9`, Serum MNGO/USDC `3d4rzwpy9iGdCZvgxcu7B1YocYffVLsQXPXkBZKt2zLc` (addresses from `mango-client-v3` `ids.json`; verify). Needs the account snapshot at the window start plus every write in order. |

Vendor feeds give top-of-book and depth for the centralized venues; only chain replay proves what Mango itself saw.
Cross-check a vendor series against chain data wherever both exist.

## Real-Time Manipulation Detection Checklist

Reusable for any oracle-priced perp/margin venue. Thresholds below are **illustrative starting points to be calibrated on your own history**, not derived from this incident.

| # | Signal | Definition | Example alert rule |
|---|---|---|---|
| 1 | **Open-interest-to-spot-depth ratio** | `OI_notional(market) / spot depth within ±X% of mid, summed over every oracle source` (use the *thinnest* source, not the average) | Alert when ratio exceeds a multiple of its 30-day p99, or when a single account's possible PnL at +100% price exceeds a set fraction of venue free liquidity |
| 2 | **Single-entity OI share** | Largest account (or cluster of accounts sharing a funding source/signer/timing) share of OI on one side and of total OI | Alert when top cluster > e.g. 25% of OI; **cluster accounts** before measuring, since splitting across accounts is the norm |
| 3 | **Oracle-vs-TWAP divergence** | `|oracle − TWAP_n| / TWAP_n` for several windows (5m, 1h), plus dispersion between oracle inputs (max/min across sources) | Alert on a divergence above a vol-scaled bound, or when one input moves while the others do not |
| 4 | **Sudden unrealized-PnL borrow spikes** | Δ(borrowing power) of an account that came from **unrealized** perp PnL in the last N minutes, and borrow/withdraw requests that consume a large share of venue liquidity | Alert or throttle when unrealized-PnL-backed borrows exceed a cap per account / per window |
| 5 | Related: fresh-account pattern | Accounts < 1h old that deposit and immediately take a position far above typical size | Review queue |
| 6 | Related: self-trade / matched legs | Large fill whose counterparty cluster equals the taker's cluster | Flag as suspected wash/cross-trade |

Design responses that follow from the signals: haircut or cap unrealized PnL used as collateral, cap per-account OI as a function of the thinnest oracle input's depth, use TWAP/median-of-sources with outlier rejection, delay withdrawals backed by unrealized PnL.

## Caveats

- **Account roles differ across public write-ups.** Some name one MangoAccount as the long and the other as the short; others invert it or use "Account A/B" labels, and timestamps vary by a few seconds. Treat all of them as leads; resolve by reading instruction accounts and fills yourself.
- Public regulator filings describe an oracle that averaged prices from three exchanges and a price rise of over 13x (CFTC) or over 2,200% (SEC) in the exchange-traded oracle price; the CFTC complaint does not name the exchanges. Public press names FTX and AscendEX among them.
- Legal status moves: reporting says the criminal convictions were vacated/acquitted in 2025 and the government has appealed. This repo makes no legal claims.
- Dune tables and Tardis coverage dates are as read at the time of writing; re-check them.
