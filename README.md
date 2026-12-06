# Long Tail DD Agent

A token due-diligence agent for Solana tokens, built for the
**Long Tail: AI Agents with CoinGecko Data** track
(CoinGecko API × Superteam Solana Hackathon, 1–15 Dec 2026).

Give it a Solana token mint address (or a CoinGecko coin id / ticker) and it
writes a short due-diligence memo — price, market cap, volume, 7-day
volatility and drawdown, holder/liquidity signals where available, and
Solana mint-authority checks — with every figure linked to the data behind
it. It scores the token 0–100 and gives a plain verdict.

> Not financial advice. Verify before acting. Data by CoinGecko API.

## Quick start

No dependencies — Python 3.10+ standard library only.

```bash
python dd_agent.py bonk
python dd_agent.py DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263
python dd_agent.py solana --json --out memo.md
```

Options: `--json` for machine-readable output, `--out FILE` to write the
memo to a file.

Sample output (real run, 5 Dec 2026 — BONK is crashing with the market,
hence the verdict):

```
# Due-diligence memo: Bonk (BONK)

**Verdict: High risk — 44/100**  (Liquidity 0/30 · Stability 18/25 ·
Mint safety 18/25 · Coverage 8/20)

| Price | $0.000002 |
| Market cap | $147.83M |
| 24h volume | $38.74M |
| 24h change | -16.6% |
| 7d max drawdown | -26.9% |
| Mint authority | renounced |
| Freeze authority | LIVE |
| Onchain supply | 87,994,263,048,729.00 |
```

Full sample memo: [docs/sample-report-bonk.md](docs/sample-report-bonk.md)

![Memo — verdict and snapshot](screenshots/memo-top.svg)
![Memo — risk flags and sources](screenshots/memo-flags.svg)

## How it works

1. **Resolve** the input: a base58 string (32–44 chars) is treated as a
   Solana mint address; anything else is resolved to a CoinGecko coin id
   via `/search`.
2. **Gather (CoinGecko):** onchain token data, pools, token info and top
   holders when an API key is present; market data, 7-day price history
   and same-category comparables always (public endpoints, no key needed).
3. **Gather (Solana):** reads the mint account from Solana main-net RPC
   and decodes mint authority, freeze authority and supply. Read-only —
   no wallet, no signing, no payments.
4. **Score (transparent, 0–100):** Liquidity 30 · Stability 25 ·
   Mint safety 25 · Coverage 20. Verdict bands: ≥75 "Worth a closer
   look", 50–74 "Proceed with caution", 25–49 "High risk",
   <25 "Avoid / insufficient data".
5. **Report:** a Markdown memo with a Sources section — every number
   traceable to CoinGecko or Solana.

## API key (optional, free)

The core works with no key. A complimentary CoinGecko Analyst key
(500k calls, 500 RPM, free until 31 Dec) unlocks pool detail, token
info and top holders. Claim it by **12 Dec 2026, 23:59 UTC** via the
hackathon access form: https://tally.so/r/4arjxO

```bash
cp .env.example .env   # then put your key in .env — never commit it
```

```env
COINGECKO_API_KEY=your_key_here
SOLANA_RPC_URL=https://api.mainnet-beta.solana.com
```

## How CoinGecko API is used

| Endpoint | Used for | Key needed? |
|---|---|---|
| `GET /onchain/networks/solana/tokens/{address}` | Price, market cap, FDV, 24h volume, total reserve, top pools | Yes (Analyst) |
| `GET /onchain/networks/solana/tokens/{address}/pools` | Per-pool liquidity and volume | Yes (Analyst) |
| `GET /onchain/networks/solana/tokens/{address}/info` | Token metadata | Yes (Analyst) |
| `GET /onchain/networks/solana/tokens/{address}/top_holders` | Holder concentration | Yes (Analyst) |
| `GET /coins/{id}` | Market data, categories, supply | No |
| `GET /coins/{id}/market_chart?days=7` | Volatility and 7-day drawdown | No |
| `GET /coins/markets?category=` | Same-category comparables | No |
| `GET /search` | Ticker → coin id | No |
| `GET /simple/price` | Fallback price check | No |

When an endpoint needs a key and none is set, the agent says so in the
memo instead of inventing a number, and suggests passing the CoinGecko
id. Verified live 5 Dec 2026: the onchain endpoints return 401 without a
key; all `coins/*` endpoints work key-free.

## How Solana is used

- The subject of every report is a **Solana token**: input is a Solana
  mint address, resolved through the coin's `platforms.solana` field
  when a CoinGecko id is given.
- The agent reads the **mint account on Solana main-net** via JSON-RPC
  (`getAccountInfo`, base64) and decodes the SPL mint layout to report
  mint authority (live vs renounced), freeze authority and on-chain
  supply — the single most important safety signal for a long-tail
  token. Read-only; no wallet connection, no transaction, no payment.
- Results link out to the token on Solscan.

## Project status

Built from scratch on 5 Dec 2026 for this hackathon (one project, one
track: AI Agents). No prior code, no template, no Builder Kit recipe
re-skinned — the Builder Kit was read for reference only.

## License

MIT — see [LICENSE](LICENSE).
