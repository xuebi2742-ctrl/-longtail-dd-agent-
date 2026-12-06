#!/usr/bin/env python3
"""Long Tail DD Agent — token due-diligence agent for Solana tokens.

Give it a Solana token mint address (or a CoinGecko coin id / ticker) and it
writes a short due-diligence memo in which every figure links back to the
data behind it.

Data sources
------------
* CoinGecko API (public REST, no key needed for the core endpoints):
  onchain token data, market data, 7-day price history, search, markets.
  With a complimentary Analyst key (COINGECKO_API_KEY) it also unlocks
  pool detail, token info and top holders.
* Solana main-net RPC (SOLANA_RPC_URL, default public endpoint):
  reads the mint account to check mint authority / freeze authority /
  supply. Read-only. No wallet, no signing, no payments.

Usage
-----
    python dd_agent.py <mint-address | coingecko-id | ticker>
    python dd_agent.py DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263
    python dd_agent.py solana --json --out memo.md

Environment (.env, see .env.example — never commit real keys)
---------------------------------------------------------------
    COINGECKO_API_KEY   optional Analyst key (unlocks pools / info / holders)
    SOLANA_RPC_URL      optional Solana RPC endpoint override

Attribution: Data by CoinGecko API.
"""

import base64
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.0.0"
PUBLIC_API = "https://api.coingecko.com/api/v3"
PRO_API = "https://pro-api.coingecko.com/api/v3"
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"
USER_AGENT = "longtail-dd-agent/1.0 (+https://github.com/xuebi2742-ctrl/longtail-dd-agent)"


# --------------------------------------------------------------------------
# small HTTP helpers
# --------------------------------------------------------------------------

def http_get_json(url, headers=None, timeout=25):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            body = {"error": str(e)}
        return e.code, body
    except Exception as e:  # network down, DNS, timeout
        return 0, {"error": str(e)}


def http_post_json(url, payload, timeout=25):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            body = {"error": str(e)}
        return e.code, body
    except Exception as e:
        return 0, {"error": str(e)}


# --------------------------------------------------------------------------
# CoinGecko client
# --------------------------------------------------------------------------

class CoinGecko:
    """Thin client. Public API needs no key; an Analyst key unlocks more."""

    def __init__(self, api_key=None):
        self.api_key = api_key or os.environ.get("COINGECKO_API_KEY") or None
        self.base = PRO_API if self.api_key else PUBLIC_API
        self.key_locked = []  # endpoint labels that need a key
        self.last_status = None  # HTTP status of the most recent call
        self.calls = 0

    def _headers(self):
        h = {"User-Agent": USER_AGENT}
        if self.api_key:
            h["x-cg-pro-api-key"] = self.api_key
        return h

    def get(self, path, label, params=None):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        for attempt in range(4):
            status, body = http_get_json(url, self._headers())
            self.calls += 1
            self.last_status = status
            if status == 429:  # rate limited: back off and retry
                time.sleep(6 * (attempt + 1))
                continue
            if status == 401:
                self.key_locked.append(label)
                return None
            if status == 200:
                return body
            if status == 404:
                return None
            if status == 0:
                return None
            time.sleep(1.0)
        return None

    def polite_pause(self):
        # Public API is ~10-30 calls/min; stay well inside it.
        if not self.api_key:
            time.sleep(1.2)


def fmt_usd(v):
    if v is None:
        return "n/a"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "n/a"
    if v >= 1_000_000_000:
        return f"${v / 1e9:.2f}B"
    if v >= 1_000_000:
        return f"${v / 1e6:.2f}M"
    if v >= 1_000:
        return f"${v / 1e3:.1f}K"
    if v >= 1:
        return f"${v:,.2f}"
    if v > 0:
        return f"${v:.6f}"
    return "$0"


def fmt_pct(v):
    if v is None:
        return "n/a"
    try:
        return f"{float(v):+.1f}%"
    except (TypeError, ValueError):
        return "n/a"


# --------------------------------------------------------------------------
# Solana RPC — read the mint account (read-only, no wallet)
# --------------------------------------------------------------------------

def solana_mint_check(mint, rpc_url):
    """Decode an SPL mint account: mint authority, freeze authority, supply.

    Mint layout: [mint_auth_option u32][mint_auth 32B][supply u64 LE]
    [decimals u8][is_initialized u8][freeze_auth_option u32][freeze_auth 32B]
    Returns dict with keys or {"error": ...}.
    """
    status, body = http_post_json(rpc_url, {
        "jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
        "params": [mint, {"encoding": "base64"}],
    })
    result = body.get("result") if isinstance(body, dict) else None
    if status != 200 or not isinstance(result, dict) or not result.get("value"):
        # http_post_json returns {"error": "<string>"} on HTTP/network failure,
        # while a JSON-RPC error is {"error": {"message": ...}} — handle both,
        # so any RPC failure degrades to "unavailable" instead of crashing.
        err_obj = body.get("error") if isinstance(body, dict) else None
        if isinstance(err_obj, dict):
            err = err_obj.get("message", "account not found")
        elif err_obj:
            err = str(err_obj)
        else:
            err = "account not found"
        return {"error": f"Solana RPC: {err}"}
    raw_b64 = body["result"]["value"]["data"][0]
    raw = base64.b64decode(raw_b64)
    if len(raw) < 82:
        return {"error": "Solana RPC: unexpected mint account size"}
    mint_auth_live = int.from_bytes(raw[0:4], "little") == 1
    mint_auth = base64.b64encode(raw[4:36]).decode() if mint_auth_live else None
    supply_raw = int.from_bytes(raw[36:44], "little")
    decimals = raw[44]
    freeze_live = int.from_bytes(raw[45:49], "little") == 1
    freeze_auth = base64.b64encode(raw[49:81]).decode() if freeze_live else None
    return {
        "mint_authority_live": mint_auth_live,
        "mint_authority": mint_auth,
        "freeze_authority_live": freeze_live,
        "freeze_authority": freeze_auth,
        "supply_raw": supply_raw,
        "decimals": decimals,
        "supply": supply_raw / (10 ** decimals) if decimals is not None else None,
    }


# --------------------------------------------------------------------------
# The agent
# --------------------------------------------------------------------------

class DueDiligence:
    def __init__(self, query):
        self.query = query
        self.cg = CoinGecko()
        self.rpc_url = os.environ.get("SOLANA_RPC_URL") or DEFAULT_RPC
        self.mint = None
        self.coin_id = None
        self.name = None
        self.symbol = None
        self.flags = []      # (severity, text)  severity: high | medium | info
        self.sources = []    # (label, url)
        self.data = {}

    # -- input resolution ---------------------------------------------------

    def resolve(self):
        q = self.query.strip()
        # Base58-ish, 32-44 chars -> treat as a Solana mint address.
        b58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        if 32 <= len(q) <= 44 and all(c in b58 for c in q):
            self.mint = q
            return
        # Otherwise a CoinGecko id (or ticker -> search).
        self.coin_id = q.lower()
        status, body = http_get_json(
            f"{self.cg.base}/search?query={urllib.parse.quote(q)}",
            self.cg._headers())
        if status == 200 and body.get("coins"):
            exact = [c for c in body["coins"]
                     if c["id"] == q.lower() or c["symbol"].lower() == q.lower()]
            pick = exact[0] if exact else body["coins"][0]
            self.coin_id = pick["id"]
            self.name, self.symbol = pick.get("name"), pick.get("symbol")

    # -- data gathering -----------------------------------------------------

    def gather(self):
        cg = self.cg
        if self.mint:
            self._gather_onchain()
        if self.coin_id:
            self._gather_coin()
        # Coin id input: find the Solana mint from the coin's platforms
        # and run the onchain mint check on it too.
        if not self.mint and self.data.get("coin"):
            sol_mint = (self.data["coin"].get("platforms") or {}).get("solana")
            if sol_mint:
                self.mint = sol_mint
        if self.mint:
            self._gather_solana()

    def _gather_onchain(self):
        cg = self.cg
        tok = cg.get(f"/onchain/networks/solana/tokens/{self.mint}",
                     "onchain token")
        cg.polite_pause()
        if tok and tok.get("data"):
            a = tok["data"]["attributes"]
            self.data["onchain"] = a
            self.name = a.get("name") or self.name
            self.symbol = a.get("symbol") or self.symbol
            self.coin_id = a.get("coingecko_coin_id") or self.coin_id
            self.sources.append(("CoinGecko onchain token",
                                 f"https://www.coingecko.com/en/coins/{self.coin_id}"
                                 if self.coin_id else
                                 f"https://api.coingecko.com/api/v3/onchain/networks/solana/tokens/{self.mint}"))
        elif cg.last_status == 401:
            # Key-gated endpoint (verified live 2026-12-05): NOT "no record".
            self.data["onchain_locked"] = True
            self.flags.append(("info", "CoinGecko onchain lookup needs an API key "
                                       "(COINGECKO_API_KEY) — without it, pass the "
                                       "CoinGecko id instead, e.g. `python dd_agent.py bonk`."))
        elif cg.last_status == 404:
            self.flags.append(("high", "CoinGecko has no onchain record for this mint — "
                                       "unlisted / brand-new / possibly fake address."))

        pools = cg.get(f"/onchain/networks/solana/tokens/{self.mint}/pools",
                       "pools", {"page": 1})
        cg.polite_pause()
        if pools and pools.get("data") is not None:
            self.data["pools"] = pools["data"]
        info = cg.get(f"/onchain/networks/solana/tokens/{self.mint}/info",
                      "token info")
        cg.polite_pause()
        if info and info.get("data"):
            self.data["info"] = info["data"].get("attributes", {})
        holders = cg.get(
            f"/onchain/networks/solana/tokens/{self.mint}/top_holders",
            "top holders")
        cg.polite_pause()
        if holders and holders.get("data"):
            self.data["holders"] = holders["data"]

    def _gather_coin(self):
        cg = self.cg
        coin = cg.get(f"/coins/{self.coin_id}",
                      "coin market data",
                      {"localization": "false", "tickers": "false",
                       "market_data": "true", "community_data": "false",
                       "developer_data": "false"})
        cg.polite_pause()
        if coin:
            self.data["coin"] = coin
            self.name = coin.get("name") or self.name
            self.symbol = (coin.get("symbol") or self.symbol or "").upper()
            self.sources.append(("CoinGecko coin page",
                                 f"https://www.coingecko.com/en/coins/{self.coin_id}"))
        chart = cg.get(f"/coins/{self.coin_id}/market_chart",
                       "7d price history",
                       {"vs_currency": "usd", "days": 7})
        cg.polite_pause()
        if chart and chart.get("prices"):
            self.data["chart7d"] = chart["prices"]
        # Same-category comparables for context.
        cats = (self.data.get("coin") or {}).get("categories") or []
        if cats:
            mkts = cg.get("/coins/markets", "category comparables",
                          {"vs_currency": "usd", "category": cats[0],
                           "order": "market_cap_desc", "per_page": 5, "page": 1,
                           "sparkline": "false"})
            cg.polite_pause()
            if mkts:
                self.data["comparables"] = [
                    {"id": m["id"], "symbol": m["symbol"],
                     "price": m["current_price"],
                     "market_cap": m["market_cap"],
                     "chg_24h": m["price_change_percentage_24h"]}
                    for m in mkts if m["id"] != self.coin_id][:3]
                self.sources.append(("CoinGecko category markets",
                                     f"https://www.coingecko.com/en/categories/{cats[0].lower().replace(' ', '-')}"))

    def _gather_solana(self):
        self.data["solana"] = solana_mint_check(self.mint, self.rpc_url)
        self.sources.append(("Solana RPC (mint account)",
                             "https://solscan.io/token/" + self.mint))

    # -- scoring --------------------------------------------------------------

    def score(self):
        on = self.data.get("onchain") or {}
        coin = (self.data.get("coin") or {}).get("market_data") or {}
        sol = self.data.get("solana") or {}
        s = {"liquidity": 0, "stability": 0, "mint_safety": 0, "coverage": 0}
        max_pts = {"liquidity": 30, "stability": 25, "mint_safety": 25, "coverage": 20}

        # Liquidity: total reserve across pools, or 24h volume as fallback.
        reserve = None
        try:
            reserve = float(on.get("total_reserve_in_usd") or 0) or None
        except (TypeError, ValueError):
            reserve = None
        if reserve is None and self.data.get("pools"):
            reserve = sum(float(p.get("attributes", {}).get("reserve_in_usd") or 0)
                          for p in self.data["pools"])
        if reserve:
            s["liquidity"] = 30 if reserve >= 1_000_000 else \
                22 if reserve >= 200_000 else \
                14 if reserve >= 50_000 else 6
            if reserve < 50_000:
                self.flags.append(("high", f"Thin liquidity: about {fmt_usd(reserve)} "
                                           "total reserve — easy to move, hard to exit."))
        else:
            self.flags.append(("medium", "No liquidity figure available."))

        # Stability: 7-day volatility and drawdown.
        prices = [p[1] for p in self.data.get("chart7d") or []]
        if len(prices) > 10:
            rets = [(prices[i] / prices[i - 1] - 1) for i in range(1, len(prices))]
            vol = statistics.pstdev(rets) * math.sqrt(len(rets)) * 100
            peak, dd = prices[0], 0.0
            for p in prices:
                peak = max(peak, p)
                dd = min(dd, p / peak - 1)
            self.data["vol7d"] = vol
            self.data["maxdd7d"] = dd * 100
            s["stability"] = 25 if vol < 15 else 18 if vol < 30 else \
                10 if vol < 60 else 4
            if dd <= -0.30:
                self.flags.append(("high", f"Sharp 7-day drawdown: {dd * 100:.1f}% from the peak."))
            elif dd <= -0.15:
                self.flags.append(("medium", f"7-day drawdown {dd * 100:.1f}% from the peak."))
        chg24 = coin.get("price_change_percentage_24h")
        if chg24 is not None and abs(chg24) >= 40:
            self.flags.append(("medium", f"Extreme 24h move: {chg24:+.1f}%."))

        # Mint safety (Solana onchain truth).
        if not sol:
            self.flags.append(("info", "Solana mint check not run — no Solana "
                                       "mint address was available for this input."))
            s["mint_safety"] = 0
        elif sol.get("error"):
            self.flags.append(("info", f"Solana mint check unavailable: {sol['error']}"))
            s["mint_safety"] = 10
        else:
            if sol.get("mint_authority_live"):
                self.flags.append(("high", "Mint authority is LIVE — supply can still be "
                                           "inflated by the holder of that authority."))
                s["mint_safety"] = 0
            else:
                s["mint_safety"] = 18
                self.flags.append(("info", "Mint authority renounced — supply is fixed."))
            if sol.get("freeze_authority_live"):
                self.flags.append(("medium", "Freeze authority is LIVE — balances can be frozen."))
            else:
                s["mint_safety"] += 7
                self.flags.append(("info", "No freeze authority — balances cannot be frozen."))

        # Coverage: how much of the picture we actually got.
        have = sum([bool(on), bool(coin), bool(self.data.get("chart7d")),
                    bool(self.data.get("pools")), bool(self.data.get("holders")),
                    bool(self.data.get("info"))])
        s["coverage"] = min(20, have * 4)
        if "pools" in self.cg.key_locked or "token info" in self.cg.key_locked:
            self.flags.append(("info", "Pool detail / token info / top holders need a "
                                       "CoinGecko Analyst key (COINGECKO_API_KEY) — "
                                       "claim free by 12 Dec via the hackathon access form."))
        total = sum(s.values())
        verdict = ("Worth a closer look" if total >= 75 else
                   "Proceed with caution" if total >= 50 else
                   "High risk" if total >= 25 else
                   "Avoid / insufficient data")
        return s, max_pts, total, verdict

    # -- report ---------------------------------------------------------------

    def memo(self):
        on = self.data.get("onchain") or {}
        coin = (self.data.get("coin") or {}).get("market_data") or {}
        sol = self.data.get("solana") or {}
        s, max_pts, total, verdict = self.score()

        price = on.get("price_usd") or coin.get("current_price", {}).get("usd")
        mcap = on.get("market_cap_usd") or coin.get("market_cap", {}).get("usd")
        fdv = on.get("fdv_usd") or coin.get("fully_diluted_valuation", {}).get("usd")
        vol24 = (on.get("volume_usd") or {}).get("h24") or \
            coin.get("total_volume", {}).get("usd")

        lines = []
        lines.append(f"# Due-diligence memo: {self.name or self.query} "
                     f"({(self.symbol or '').upper()})")
        lines.append("")
        lines.append(f"**Verdict: {verdict} — {total}/100**  "
                     f"(Liquidity {s['liquidity']}/{max_pts['liquidity']} · "
                     f"Stability {s['stability']}/{max_pts['stability']} · "
                     f"Mint safety {s['mint_safety']}/{max_pts['mint_safety']} · "
                     f"Coverage {s['coverage']}/{max_pts['coverage']})")
        lines.append("")
        lines.append("## Snapshot")
        lines.append("")
        if self.data.get("onchain_locked"):
            lines.append("> CoinGecko onchain data for this mint needs an API key "
                         "(`COINGECKO_API_KEY`). Market figures below come from the "
                         "Solana mint check only — rerun with a key, or pass the "
                         "CoinGecko id (e.g. `bonk`), for the full picture.")
            lines.append("")
        lines.append("| Figure | Value |")
        lines.append("|---|---|")
        lines.append(f"| Price | {fmt_usd(price)} |")
        lines.append(f"| Market cap | {fmt_usd(mcap)} |")
        lines.append(f"| Fully diluted valuation | {fmt_usd(fdv)} |")
        lines.append(f"| 24h volume | {fmt_usd(vol24)} |")
        lines.append(f"| 24h change | {fmt_pct(coin.get('price_change_percentage_24h'))} |")
        lines.append(f"| 7d change | {fmt_pct((coin.get('price_change_percentage_7d_in_currency') or {}).get('usd'))} |")
        if "vol7d" in self.data:
            lines.append(f"| 7d volatility (annualised) | {self.data['vol7d']:.1f}% |")
            lines.append(f"| 7d max drawdown | {self.data['maxdd7d']:.1f}% |")
        if sol and not sol.get("error"):
            lines.append(f"| Mint authority | {'LIVE — can mint more' if sol.get('mint_authority_live') else 'renounced'} |")
            lines.append(f"| Freeze authority | {'LIVE' if sol.get('freeze_authority_live') else 'none'} |")
            lines.append(f"| Onchain supply | {sol.get('supply'):,.2f} |" if sol.get("supply") is not None else "| Onchain supply | n/a |")
        lines.append("")
        if self.data.get("pools"):
            lines.append("## Top pools (liquidity)")
            lines.append("")
            for p in self.data["pools"][:5]:
                a = p.get("attributes", {})
                lines.append(f"- {a.get('name', p.get('id'))}: "
                             f"reserve {fmt_usd(a.get('reserve_in_usd'))}, "
                             f"24h volume {fmt_usd((a.get('volume_usd') or {}).get('h24'))}")
            lines.append("")
        if self.data.get("holders"):
            top = self.data["holders"][:5]
            lines.append("## Top holders")
            lines.append("")
            for h in top:
                a = h.get("attributes", {})
                lines.append(f"- `{a.get('address', '')[:12]}…`: "
                             f"{a.get('percentage', 'n/a')}% of supply")
            lines.append("")
        if self.data.get("comparables"):
            lines.append("## Same-category comparables")
            lines.append("")
            for c in self.data["comparables"]:
                lines.append(f"- {c['symbol'].upper()}: {fmt_usd(c['price'])}, "
                             f"mcap {fmt_usd(c['market_cap'])}, 24h {fmt_pct(c['chg_24h'])}")
            lines.append("")
        lines.append("## Risk flags")
        lines.append("")
        sev_rank = {"high": 0, "medium": 1, "info": 2}
        for sev, text in sorted(self.flags, key=lambda f: sev_rank[f[0]]):
            lines.append(f"- **{sev.upper()}** — {text}")
        if not self.flags:
            lines.append("- None found in the data pulled.")
        lines.append("")
        lines.append("## Sources")
        lines.append("")
        for label, url in self.sources:
            lines.append(f"- {label}: {url}")
        if self.mint:
            lines.append("- CoinGecko onchain API: "
                         f"https://api.coingecko.com/api/v3/onchain/networks/solana/tokens/{self.mint}")
        lines.append("")
        lines.append(f"_Generated by Long Tail DD Agent v{VERSION} · "
                     "Data by CoinGecko API · "
                     "Not financial advice — verify before acting._")
        return "\n".join(lines)

    def as_json(self):
        on = self.data.get("onchain") or {}
        coin = (self.data.get("coin") or {}).get("market_data") or {}
        s, _, total, verdict = self.score()
        return {
            "query": self.query, "mint": self.mint, "coin_id": self.coin_id,
            "name": self.name, "symbol": self.symbol,
            "price_usd": on.get("price_usd") or coin.get("current_price", {}).get("usd"),
            "market_cap_usd": on.get("market_cap_usd") or coin.get("market_cap", {}).get("usd"),
            "fdv_usd": on.get("fdv_usd") or coin.get("fully_diluted_valuation", {}).get("usd"),
            "volume_24h_usd": (on.get("volume_usd") or {}).get("h24") or coin.get("total_volume", {}).get("usd"),
            "scores": s, "total": total, "verdict": verdict,
            "flags": [{"severity": sev, "text": t} for sev, t in self.flags],
            "key_locked_endpoints": self.cg.key_locked,
            "sources": [{"label": l, "url": u} for l, u in self.sources],
        }


def main(argv):
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0
    query = argv[1]
    as_json = "--json" in argv
    out = None
    if "--out" in argv:
        out = argv[argv.index("--out") + 1]
    agent = DueDiligence(query)
    agent.resolve()
    print(f"Resolving {query!r} ...", file=sys.stderr)
    agent.gather()
    if as_json:
        text = json.dumps(agent.as_json(), indent=2, ensure_ascii=False)
    else:
        text = agent.memo()
    if out:
        with open(out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print(f"Wrote {out}", file=sys.stderr)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
