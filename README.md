# Long Tail DD Agent

A token due-diligence agent for Solana tokens, built for the
**Long Tail: AI Agents with CoinGecko Data** track
(CoinGecko API × Superteam Solana Hackathon, 1–15 Dec 2026).

Give it a Solana token mint address (or a CoinGecko coin id / ticker) and it
writes a due-diligence memo — liquidity depth, 30-day stability and
drawdown, holder concentration, dilution and wash-trading tells, and Solana
mint-authority checks — with every figure linked to the data behind it and
**every lost point explained in an audit trail**. It scores the token
0–100, gives a plain verdict, can rank a whole watchlist, and can gate a
cron job with an alert threshold.

> Not financial advice. Verify before acting. Data by CoinGecko API.

## Quick start

No dependencies — Python 3.10+ standard library only. No API key needed
for the core.

```bash
python dd_agent.py bonk
python dd_agent.py DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263
python dd_agent.py bonk solana jupiter-exchange-solana   # compare + rank
python dd_agent.py --watchlist watchlist.txt --alert-below 50
python dd_agent.py bonk --json --out memo.md --json-out memo.json
```

Options: `--json` machine-readable output, `--out FILE` Markdown memo,
`--json-out FILE` JSON alongside the memo, `--watchlist FILE` one query
per line (`#` comments allowed), `--alert-below N` exit code 2 when any
scanned token scores below N (for cron / CI gating).

Sample output (real run, 15 Dec 2026):

```
# Due-diligence memo: Bonk (BONK)

**Verdict: Proceed with caution — 74/100**  (Liquidity 23/25 ·
Stability 13/20 · Mint Safety 12/20 · Market Structure 10/10 ·
Coverage 5/10)

> Scored on 85/100 measurable points, rescaled. Not measured:
> concentration (Solana RPC rate-limits getTokenLargestAccounts
> on the public endpoint; set SOLANA_RPC_URL).

| Price | $0.000002 |
| Market cap | $155.54M |
| FDV / market cap | 1.00x |
| 24h volume / market cap | 6.6% |
| 24h volume vs 30d median | 0.5x |
| 30d max drawdown | -32.5% |
| Recovery off 30d trough | +8.4% |
| Markets / pairs (tickers) | 67 / 100 |
| Median bid-ask spread | 0.56% |
| Mint authority | renounced |
| Freeze authority | LIVE |
```

Full sample memo: [docs/sample-report-bonk.md](docs/sample-report-bonk.md)

![Memo — verdict and snapshot](screenshots/memo-top.svg)
![Memo — risk flags and sources](screenshots/memo-flags.svg)

(Screenshots show the v1 memo layout; v2 keeps the same flow and adds the
audit-trail table and the extra snapshot rows above.)

## What it checks

| Category | Points | Signals |
|---|---:|---|
| Liquidity | 25 | Pool reserve with a key; without one, ticker depth: converted volume, market count, median bid-ask spread, top-market share |
| Stability | 20 | 30-day annualised volatility, max drawdown, recovery off the trough, worst single day, distance from ATH |
| Mint safety | 20 | Mint authority and freeze authority decoded from the Solana mint account; SPL Token vs Token-2022 program |
| Holder concentration | 15 | Top 1/10/20 token accounts as a share of on-chain supply (Solana RPC) |
| Market structure | 10 | FDV/market-cap dilution, circulating share, volume/market-cap turnover (wash-trading and illiquidity tells), 24h volume vs its 30-day median (volume anomaly), stale/anomalous ticker share |
| Coverage | 10 | How many of the 8 data sources were actually obtained |

A category that cannot be measured from live data is **excluded and the
total rescaled to 100**, with the reason printed in the memo — never
silently scored zero, never filled with an invented number. Every
deduction is listed with its reason and an evidence link.

Verdict bands: ≥75 "Worth a closer look", 50–74 "Proceed with caution",
25–49 "High risk", <25 "Avoid / insufficient data".

## How it works

1. **Resolve** the input: a base58 string (32–44 chars) is treated as a
   Solana mint address; anything else is resolved to a CoinGecko coin id
   via `/search`.
2. **Gather (CoinGecko):** coin market data, 30-day price/volume history,
   exchange tickers and same-category comparables always (public
   endpoints, no key); onchain token data, pools, token info and top
   holders when an API key is present.
3. **Gather (Solana):** reads the mint account from Solana main-net RPC
   (`getAccountInfo`) and decodes mint authority, freeze authority,
   supply and owning token program; reads the largest token accounts
   (`getTokenLargestAccounts`) for holder concentration. Read-only —
   no wallet, no signing, no payments.
4. **Analyse:** volatility, drawdown/recovery, dilution, turnover,
   volume anomaly and ticker-depth statistics computed from the fetched
   series.
5. **Score + report:** six transparent categories, a Markdown memo with
   risk flags, a points-lost audit trail and a Sources section; JSON on
   request; ranked table for multi-token scans.

## API key (optional)

The core works with no key. A complimentary CoinGecko Analyst key
unlocks the onchain endpoints (pool reserve, token info, CoinGecko's
top-holders view). The hackathon claim form closed 12 Dec 2026; any
Analyst key works the same way.

```bash
cp .env.example .env   # then put your key in .env — never commit it
```

```env
COINGECKO_API_KEY=your_key_here
SOLANA_RPC_URL=https://api.mainnet-beta.solana.com
```

`SOLANA_RPC_URL` is worth setting to your own endpoint: the public
endpoint rate-limits `getTokenLargestAccounts`, and holder concentration
is then reported as not measured instead of guessed.

## How CoinGecko API is used

| Endpoint | Used for | Key needed? |
|---|---|---|
| `GET /search` | Ticker → coin id | No |
| `GET /coins/{id}` | Market data, ATH distance, supply, categories, platforms.solana mint | No |
| `GET /coins/{id}/market_chart?days=30` | Volatility, drawdown, recovery, volume anomaly | No |
| `GET /coins/{id}/tickers?depth=true` | Liquidity depth: converted volume, spread, market count, stale/anomalous share | No |
| `GET /coins/markets?category=` | Same-category comparables | No |
| `GET /onchain/networks/solana/tokens/{address}` | Price, market cap, FDV, total reserve | Yes (Analyst) |
| `GET /onchain/networks/solana/tokens/{address}/pools` | Per-pool liquidity and volume | Yes (Analyst) |
| `GET /onchain/networks/solana/tokens/{address}/info` | Token metadata | Yes (Analyst) |
| `GET /onchain/networks/solana/tokens/{address}/top_holders` | CoinGecko holder view | Yes (Analyst) |

When an endpoint needs a key and none is set, the agent says so in the
memo and scores from the key-free signals instead. Verified live
5 Dec 2026 and again 15 Dec 2026: the onchain endpoints return 401
without a key; all `coins/*` endpoints above work key-free.

## How Solana is used

- The subject of every report is a **Solana token**: input is a Solana
  mint address, resolved through the coin's `platforms.solana` field
  when a CoinGecko id is given.
- The agent reads the **mint account on Solana main-net** via JSON-RPC
  (`getAccountInfo`, base64) and decodes the SPL mint layout to report
  mint authority (live vs renounced), freeze authority, on-chain supply
  and the owning program (SPL Token vs Token-2022, whose extensions can
  add transfer fees or a permanent delegate) — the single most
  important safety signal for a long-tail token.
- It reads the **largest token accounts** (`getTokenLargestAccounts`)
  to measure holder concentration against on-chain supply, labelled in
  the memo as an upper bound (the largest accounts are usually
  exchange/pool wallets).
- Read-only throughout; no wallet connection, no transaction, no
  payment. Results link out to the token on Solscan.

## Project status

Built from scratch on 5 Dec 2026 for this hackathon (one project, one
track: AI Agents). v2 (15 Dec 2026) added ticker-depth liquidity,
30-day stability/drawdown analytics, holder concentration, market-
structure signals, the points-lost audit trail, watchlist ranking and
alert thresholds. No prior code, no template, no Builder Kit recipe
re-skinned — the Builder Kit was read for reference only.

## License

MIT — see [LICENSE](LICENSE).
