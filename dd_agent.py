#!/usr/bin/env python3
"""Long Tail DD Agent — token due-diligence agent for Solana tokens.

Give it a Solana token mint address (or a CoinGecko coin id / ticker) and it
writes a due-diligence memo in which every figure links back to the data
behind it, every lost point is explained, and every risk flag carries its
evidence.

What it checks (all from real, live data — nothing invented)
-------------------------------------------------------------
* Liquidity depth: pool reserve with a key; without one, exchange tickers
  (converted volume, market count, bid-ask spread, top-market share).
* Stability: 30-day volatility, max drawdown, recovery off the trough,
  distance from all-time high.
* Mint safety: Solana mint/freeze authority decoded from the mint account,
  plus which token program owns the mint (SPL Token vs Token-2022).
* Holder concentration: top token accounts from Solana RPC
  (getTokenLargestAccounts) as a share of on-chain supply.
* Market structure: FDV/market-cap dilution, circulating vs total supply,
  volume/market-cap turnover (wash-trading and illiquidity tells),
  24h volume vs its own 30-day median (volume anomaly), stale/anomalous
  ticker share reported by CoinGecko.
* Coverage: how much of the picture was actually obtained. A category that
  could not be measured is excluded and the total is rescaled to 100 —
  the memo says so instead of silently scoring it zero.

Data sources
------------
* CoinGecko API (public REST, no key needed for the core endpoints):
  search, coin market data, 30-day price/volume history, tickers,
  category markets. With a complimentary Analyst key (COINGECKO_API_KEY)
  it also unlocks onchain token data, pool detail, token info and
  CoinGecko's own top-holders view.
* Solana main-net RPC (SOLANA_RPC_URL, default public endpoint):
  getAccountInfo (mint layout), getTokenSupply, getTokenLargestAccounts.
  Read-only. No wallet, no signing, no payments.

Usage
-----
    python dd_agent.py bonk
    python dd_agent.py DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263
    python dd_agent.py bonk solana jupiter-exchange-solana   # compare
    python dd_agent.py --watchlist watchlist.txt --alert-below 50
    python dd_agent.py bonk --json --out memo.md --json-out memo.json

Exit code is 2 when any scanned token scores below --alert-below
(default: no alert threshold), so the agent can gate a cron job or a
watchlist sweep. 0 otherwise.

Environment (.env, see .env.example — never commit real keys)
---------------------------------------------------------------
    COINGECKO_API_KEY   optional Analyst key (unlocks onchain endpoints)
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

VERSION = "2.0.0"
PUBLIC_API = "https://api.coingecko.com/api/v3"
PRO_API = "https://pro-api.coingecko.com/api/v3"
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"
USER_AGENT = "longtail-dd-agent/2.0 (+https://github.com/xuebi2742-ctrl/-longtail-dd-agent-)"
SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"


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
        self.last_status = None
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
            if status in (404, 0):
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


def fmt_pct(v, digits=1):
    if v is None:
        return "n/a"
    try:
        return f"{float(v):+.{digits}f}%"
    except (TypeError, ValueError):
        return "n/a"


def _f(v):
    """float-or-None, tolerant of strings/None."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Solana RPC — mint account, supply, largest holders (read-only, no wallet)
# --------------------------------------------------------------------------

def _rpc(rpc_url, method, params, retries=3):
    """JSON-RPC call with backoff. Returns (result_value, error_str)."""
    for attempt in range(retries):
        status, body = http_post_json(rpc_url, {
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
        })
        if status == 200 and isinstance(body, dict) and "result" in body:
            return body["result"], None
        err_obj = body.get("error") if isinstance(body, dict) else None
        if isinstance(err_obj, dict):
            err = err_obj.get("message", "rpc error")
        elif err_obj:
            err = str(err_obj)
        elif status == 429:
            err = "rate limited (429)"
        else:
            err = f"http {status}"
        # getTokenLargestAccounts is heavy and the public endpoint 429s it
        # often; back off, then degrade honestly instead of crashing.
        if status == 429 and attempt < retries - 1:
            time.sleep(4 * (attempt + 1))
            continue
        return None, err
    return None, "rate limited (429)"


def solana_mint_check(mint, rpc_url):
    """Decode an SPL mint account: authorities, supply, owning program.

    Mint layout: [mint_auth_option u32][mint_auth 32B][supply u64 LE]
    [decimals u8][is_initialized u8][freeze_auth_option u32][freeze_auth 32B]
    Returns dict with keys or {"error": ...}.
    """
    result, err = _rpc(rpc_url, "getAccountInfo",
                       [mint, {"encoding": "base64"}])
    if err or not isinstance(result, dict) or not result.get("value"):
        return {"error": f"Solana RPC: {err or 'account not found'}"}
    value = result["value"]
    raw = base64.b64decode(value["data"][0])
    if len(raw) < 82:
        return {"error": "Solana RPC: unexpected mint account size"}
    mint_auth_live = int.from_bytes(raw[0:4], "little") == 1
    supply_raw = int.from_bytes(raw[36:44], "little")
    decimals = raw[44]
    freeze_live = int.from_bytes(raw[45:49], "little") == 1
    owner = value.get("owner")
    program = ("Token-2022" if owner == TOKEN_2022_PROGRAM else
               "SPL Token" if owner == SPL_TOKEN_PROGRAM else owner)
    return {
        "mint_authority_live": mint_auth_live,
        "freeze_authority_live": freeze_live,
        "supply_raw": supply_raw,
        "decimals": decimals,
        "supply": supply_raw / (10 ** decimals),
        "program": program,
        "account_bytes": len(raw),
    }


def solana_holder_concentration(mint, rpc_url, supply):
    """Top token accounts as a share of supply (getTokenLargestAccounts).

    Note: the largest accounts are usually exchange / pool wallets, so this
    is an upper bound on insider concentration, and the memo says so.
    Returns dict or {"error": ...}.
    """
    result, err = _rpc(rpc_url, "getTokenLargestAccounts", [mint])
    if err or not isinstance(result, dict) or not result.get("value"):
        return {"error": f"Solana RPC: {err or 'no holder data'}"}
    accounts = []
    for a in result["value"]:
        amt = _f(a.get("uiAmount"))
        if amt is not None:
            accounts.append({"address": a.get("address"), "amount": amt})
    if not accounts or not supply:
        return {"error": "Solana RPC: empty holder list"}
    accounts.sort(key=lambda x: x["amount"], reverse=True)
    total = float(supply)
    top1 = accounts[0]["amount"] / total * 100
    top10 = sum(a["amount"] for a in accounts[:10]) / total * 100
    top20 = sum(a["amount"] for a in accounts[:20]) / total * 100
    return {
        "accounts_seen": len(accounts),
        "top1_pct": top1,
        "top10_pct": top10,
        "top20_pct": top20,
        "largest": [{"address": a["address"],
                     "pct": a["amount"] / total * 100} for a in accounts[:5]],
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
        self.flags = []       # (severity, text)  high | medium | info
        self.deductions = []  # (category, points_lost, reason, evidence_url)
        self.sources = []     # (label, url)
        self.data = {}
        self._scored = None   # cache: memo() and as_json() share one scoring

    # -- input resolution ---------------------------------------------------

    def resolve(self):
        q = self.query.strip()
        b58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        if 32 <= len(q) <= 44 and all(c in b58 for c in q):
            self.mint = q
            return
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
        if self.mint:
            self._gather_onchain()
        if self.coin_id:
            self._gather_coin()
        if not self.mint and self.data.get("coin"):
            sol_mint = (self.data["coin"].get("platforms") or {}).get("solana")
            if sol_mint:
                self.mint = sol_mint
        if self.mint:
            self._gather_solana()
        self._analyse()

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
        coin = cg.get(f"/coins/{self.coin_id}", "coin market data",
                      {"localization": "false", "tickers": "false",
                       "market_data": "true", "community_data": "true",
                       "developer_data": "false"})
        cg.polite_pause()
        if coin:
            self.data["coin"] = coin
            self.name = coin.get("name") or self.name
            self.symbol = (coin.get("symbol") or self.symbol or "").upper()
            self.sources.append(("CoinGecko coin page",
                                 f"https://www.coingecko.com/en/coins/{self.coin_id}"))
        chart = cg.get(f"/coins/{self.coin_id}/market_chart",
                       "30d price/volume history",
                       {"vs_currency": "usd", "days": 30})
        cg.polite_pause()
        if chart and chart.get("prices"):
            self.data["chart30d"] = chart["prices"]
            self.data["volumes30d"] = chart.get("total_volumes") or []
        # Exchange tickers: the key-free liquidity-depth signal.
        tickers = cg.get(f"/coins/{self.coin_id}/tickers", "tickers",
                         {"include_exchange_logo": "false", "page": 1,
                          "depth": "true"})
        cg.polite_pause()
        if tickers and tickers.get("tickers"):
            self.data["tickers"] = tickers["tickers"]
            self.sources.append(("CoinGecko tickers (markets)",
                                 f"https://www.coingecko.com/en/coins/{self.coin_id}#markets"))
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
        sol = solana_mint_check(self.mint, self.rpc_url)
        self.data["solana"] = sol
        self.sources.append(("Solana RPC (mint account)",
                             "https://solscan.io/token/" + self.mint))
        if not sol.get("error"):
            conc = solana_holder_concentration(
                self.mint, self.rpc_url, sol.get("supply"))
            self.data["concentration"] = conc
            if not conc.get("error"):
                self.sources.append(
                    ("Solana RPC (largest token accounts)",
                     "https://solscan.io/token/" + self.mint + "#holders"))

    # -- analytics ------------------------------------------------------------

    def _analyse(self):
        """Derived signals from the raw pulls. Every number here is computed
        from a fetched series; nothing is assumed."""
        d = self.data
        coin = (d.get("coin") or {}).get("market_data") or {}
        on = d.get("onchain") or {}
        price = _f(on.get("price_usd")) or _f((coin.get("current_price") or {}).get("usd"))
        mcap = _f(on.get("market_cap_usd")) or _f((coin.get("market_cap") or {}).get("usd"))
        fdv = _f(on.get("fdv_usd")) or _f((coin.get("fully_diluted_valuation") or {}).get("usd"))
        vol24 = _f((on.get("volume_usd") or {}).get("h24")) or \
            _f((coin.get("total_volume") or {}).get("usd"))
        d.update({"price": price, "mcap": mcap, "fdv": fdv, "vol24": vol24})

        # Dilution / turnover.
        if fdv and mcap:
            d["fdv_mcap_ratio"] = fdv / mcap
        circ, total_sup = _f(coin.get("circulating_supply")), _f(coin.get("total_supply"))
        if circ and total_sup:
            d["circ_pct"] = circ / total_sup * 100
        if vol24 and mcap:
            d["turnover"] = vol24 / mcap  # 24h volume as a share of mcap
        ath_chg = _f((coin.get("ath_change_percentage") or {}).get("usd"))
        if ath_chg is not None:
            d["ath_distance_pct"] = ath_chg

        # 30-day price path: volatility, drawdown, recovery, trend.
        prices = [p[1] for p in d.get("chart30d") or [] if p and p[1]]
        if len(prices) > 24:
            rets = [prices[i] / prices[i - 1] - 1 for i in range(1, len(prices))]
            # Points are ~hourly over 30d; annualise on that cadence.
            d["vol30d"] = statistics.pstdev(rets) * math.sqrt(24 * 365) * 100
            peak, dd, trough_i, peak_i = prices[0], 0.0, 0, 0
            run_peak, run_peak_i = prices[0], 0
            for i, p in enumerate(prices):
                if p > run_peak:
                    run_peak, run_peak_i = p, i
                cur = p / run_peak - 1
                if cur < dd:
                    dd, trough_i, peak_i = cur, i, run_peak_i
            d["maxdd30d"] = dd * 100
            trough = prices[trough_i]
            d["recovery_pct"] = (prices[-1] / trough - 1) * 100 if trough else None
            d["chg30d_series"] = (prices[-1] / prices[0] - 1) * 100
            # Worst single day in the window (24 hourly steps).
            worst = min((prices[i] / prices[i - 24] - 1)
                        for i in range(24, len(prices))) * 100
            d["worst_day30d"] = worst

        # Volume anomaly: last-24h volume vs the 30-day daily median.
        vols = [v[1] for v in d.get("volumes30d") or [] if v and v[1] is not None]
        if len(vols) > 48:
            daily = [vols[i] for i in range(0, len(vols), 24)]
            med = statistics.median(daily)
            if med > 0:
                d["volume_vs_median"] = (vol24 or vols[-1]) / med
                d["volume_median30d"] = med

        # Ticker depth: converted volume, spread, concentration, quality.
        tickers = d.get("tickers") or []
        if tickers:
            conv = [(_f((t.get("converted_volume") or {}).get("usd")) or 0)
                    for t in tickers]
            spreads = [_f(t.get("bid_ask_spread_percentage"))
                       for t in tickers]
            spreads = [s for s in spreads if s is not None and s >= 0]
            markets = {(t.get("market") or {}).get("identifier") or
                       (t.get("market") or {}).get("name") for t in tickers}
            stale = sum(1 for t in tickers if t.get("is_stale"))
            anomaly = sum(1 for t in tickers if t.get("is_anomaly"))
            total_conv = sum(conv)
            d["ticker_stats"] = {
                "pairs": len(tickers),
                "markets": len(markets),
                "converted_volume_usd": total_conv,
                "median_spread_pct": statistics.median(spreads) if spreads else None,
                "top_market_share_pct": (max(conv) / total_conv * 100
                                         if total_conv else None),
                "stale_pct": stale / len(tickers) * 100,
                "anomaly_pct": anomaly / len(tickers) * 100,
            }

    # -- scoring --------------------------------------------------------------
    # Six categories, 100 points. A category that cannot be measured from
    # live data is marked unavailable, excluded, and the total rescaled —
    # with the reason printed. Every point lost records a deduction with
    # its evidence link, so the score is auditable line by line.

    MAX_PTS = {"liquidity": 25, "stability": 20, "mint_safety": 20,
               "concentration": 15, "market_structure": 10, "coverage": 10}

    def _deduct(self, category, lost, reason, evidence):
        if lost > 0:
            self.deductions.append((category, round(lost, 1), reason, evidence))

    def score(self):
        if self._scored:
            return self._scored
        d = self.data
        coin_url = (f"https://www.coingecko.com/en/coins/{self.coin_id}"
                    if self.coin_id else "https://www.coingecko.com")
        sol_url = ("https://solscan.io/token/" + self.mint) if self.mint else coin_url
        s, unavailable = {}, {}

        # --- Liquidity (25): reserve with a key, ticker depth without. ---
        reserve = _f((d.get("onchain") or {}).get("total_reserve_in_usd"))
        if not reserve and d.get("pools"):
            reserve = sum(_f(p.get("attributes", {}).get("reserve_in_usd")) or 0
                          for p in d["pools"]) or None
        ts = d.get("ticker_stats")
        if reserve:
            pts = 25 if reserve >= 1_000_000 else 19 if reserve >= 200_000 \
                else 12 if reserve >= 50_000 else 5
            s["liquidity"] = pts
            self._deduct("liquidity", 25 - pts,
                         f"Pool reserve {fmt_usd(reserve)}", coin_url)
            if reserve < 50_000:
                self.flags.append(("high", f"Thin liquidity: about {fmt_usd(reserve)} "
                                           "total reserve — easy to move, hard to exit."))
        elif ts:
            vol = ts["converted_volume_usd"]
            vol_pts = 12 if vol >= 10_000_000 else 10 if vol >= 1_000_000 \
                else 7 if vol >= 100_000 else 4 if vol >= 10_000 else 1
            mkt_pts = 6 if ts["markets"] >= 20 else 4 if ts["markets"] >= 8 \
                else 2 if ts["markets"] >= 3 else 0
            spread = ts["median_spread_pct"]
            spread_pts = 7 if spread is not None and spread < 0.5 else \
                5 if spread is not None and spread < 2 else \
                2 if spread is not None and spread < 5 else 0
            s["liquidity"] = vol_pts + mkt_pts + spread_pts
            self._deduct("liquidity", 12 - vol_pts,
                         f"Ticker volume {fmt_usd(vol)} across {ts['pairs']} pairs",
                         coin_url + "#markets")
            self._deduct("liquidity", 6 - mkt_pts,
                         f"Listed on {ts['markets']} markets", coin_url + "#markets")
            self._deduct("liquidity", 7 - spread_pts,
                         f"Median bid-ask spread "
                         f"{spread:.2f}%" if spread is not None else "No spread data",
                         coin_url + "#markets")
            if spread is not None and spread >= 5:
                self.flags.append(("high", f"Median bid-ask spread {spread:.1f}% — "
                                           "exiting costs real money."))
            if ts["top_market_share_pct"] and ts["top_market_share_pct"] >= 70:
                self.flags.append(("medium",
                                   f"One market carries {ts['top_market_share_pct']:.0f}% "
                                   "of ticker volume — single-venue dependence."))
        elif d.get("vol24"):
            vol = d["vol24"]
            s["liquidity"] = 14 if vol >= 10_000_000 else 10 if vol >= 1_000_000 \
                else 6 if vol >= 100_000 else 3
            self._deduct("liquidity", 25 - s["liquidity"],
                         f"Only 24h volume ({fmt_usd(vol)}) available; "
                         "no reserve or ticker depth", coin_url)
        else:
            unavailable["liquidity"] = "no reserve, ticker or volume data"

        # --- Stability (20): 30d volatility / drawdown / worst day. ---
        if "vol30d" in d:
            vol, dd = d["vol30d"], d.get("maxdd30d", 0)
            vol_pts = 10 if vol < 60 else 8 if vol < 100 else 5 if vol < 160 else 2
            dd_pts = 10 if dd > -15 else 8 if dd > -30 else 5 if dd > -50 else 1
            s["stability"] = vol_pts + dd_pts
            self._deduct("stability", 10 - vol_pts,
                         f"30d annualised volatility {vol:.0f}%", coin_url)
            self._deduct("stability", 10 - dd_pts,
                         f"30d max drawdown {dd:.1f}%", coin_url)
            if dd <= -50:
                self.flags.append(("high", f"30-day drawdown {dd:.1f}% from the peak."))
            elif dd <= -30:
                self.flags.append(("medium", f"30-day drawdown {dd:.1f}% from the peak."))
            if d.get("worst_day30d") is not None and d["worst_day30d"] <= -25:
                self.flags.append(("medium",
                                   f"Worst single day in 30d: {d['worst_day30d']:.1f}%."))
        else:
            unavailable["stability"] = "no 30d price history"
        coin_md = (d.get("coin") or {}).get("market_data") or {}
        chg24 = _f(coin_md.get("price_change_percentage_24h"))
        if chg24 is not None and abs(chg24) >= 40:
            self.flags.append(("medium", f"Extreme 24h move: {chg24:+.1f}%."))
        if d.get("ath_distance_pct") is not None and d["ath_distance_pct"] <= -90:
            self.flags.append(("medium",
                               f"Price is {abs(d['ath_distance_pct']):.0f}% below its "
                               "all-time high."))

        # --- Mint safety (20): authorities + token program. ---
        sol = d.get("solana") or {}
        if not sol:
            unavailable["mint_safety"] = "no Solana mint address for this input"
        elif sol.get("error"):
            unavailable["mint_safety"] = sol["error"]
        else:
            pts = 0
            if sol.get("mint_authority_live"):
                self.flags.append(("high", "Mint authority is LIVE — supply can still "
                                           "be inflated by its holder."))
                self._deduct("mint_safety", 12, "Mint authority live", sol_url)
            else:
                pts += 12
                self.flags.append(("info", "Mint authority renounced — supply is fixed."))
            if sol.get("freeze_authority_live"):
                self.flags.append(("medium", "Freeze authority is LIVE — balances "
                                             "can be frozen."))
                self._deduct("mint_safety", 8, "Freeze authority live", sol_url)
            else:
                pts += 8
                self.flags.append(("info", "No freeze authority — balances cannot "
                                           "be frozen."))
            if sol.get("program") == "Token-2022":
                self.flags.append(("info", "Mint is owned by Token-2022 — extensions "
                                           "(transfer fees, permanent delegate) are "
                                           "possible; check the mint account."))
            s["mint_safety"] = pts

        # --- Holder concentration (15): top accounts vs supply. ---
        conc = d.get("concentration") or {}
        if conc and not conc.get("error"):
            top10, top1 = conc["top10_pct"], conc["top1_pct"]
            pts = 15 if top10 < 30 else 12 if top10 < 50 else \
                8 if top10 < 70 else 4 if top10 < 85 else 1
            s["concentration"] = pts
            self._deduct("concentration", 15 - pts,
                         f"Top 10 token accounts hold {top10:.1f}% of supply "
                         f"(largest {top1:.1f}%; usually exchange/pool wallets, "
                         "so an upper bound)", sol_url + "#holders")
            if top10 >= 70:
                self.flags.append(("high",
                                   f"Top 10 accounts hold {top10:.0f}% of supply — "
                                   "a few wallets can crash the price."))
            elif top10 >= 50:
                self.flags.append(("medium",
                                   f"Top 10 accounts hold {top10:.0f}% of supply."))
        else:
            unavailable["concentration"] = (
                conc.get("error") or "holder data unavailable") + \
                " (public RPC rate-limits this call; set SOLANA_RPC_URL)"
            if d.get("holders"):
                self.flags.append(("info", "CoinGecko top-holders view is in the "
                                           "memo; RPC concentration unavailable."))

        # --- Market structure (10): dilution, turnover, volume anomaly. ---
        ms_pts, ms_measured = 0, False
        ratio = d.get("fdv_mcap_ratio")
        if ratio:
            ms_measured = True
            p = 4 if ratio < 1.2 else 3 if ratio < 2 else 1 if ratio < 4 else 0
            ms_pts += p
            self._deduct("market_structure", 4 - p,
                         f"FDV is {ratio:.2f}x market cap (future dilution)",
                         coin_url)
            if ratio >= 4:
                self.flags.append(("high", f"FDV {ratio:.1f}x market cap — most of "
                                           "the supply is not yet circulating."))
        turn = d.get("turnover")
        if turn is not None:
            ms_measured = True
            p = 3 if 0.01 <= turn <= 0.5 else 1 if turn <= 1.0 else 0
            ms_pts += p
            self._deduct("market_structure", 3 - p,
                         f"24h volume is {turn * 100:.1f}% of market cap", coin_url)
            if turn > 1.0:
                self.flags.append(("medium",
                                   f"24h volume exceeds market cap "
                                   f"({turn:.1f}x) — wash-trading tell."))
            elif turn < 0.002:
                self.flags.append(("medium",
                                   "24h volume under 0.2% of market cap — "
                                   "near-untradeable."))
        vm = d.get("volume_vs_median")
        if vm is not None:
            ms_measured = True
            p = 3 if vm < 3 else 1 if vm < 8 else 0
            ms_pts += p
            self._deduct("market_structure", 3 - p,
                         f"24h volume is {vm:.1f}x its 30-day median", coin_url)
            if vm >= 8:
                self.flags.append(("medium",
                                   f"Volume spike: {vm:.0f}x the 30-day median — "
                                   "check for a pump or news event."))
        ts = d.get("ticker_stats")
        if ts and ts["anomaly_pct"] >= 20:
            self.flags.append(("medium",
                               f"CoinGecko marks {ts['anomaly_pct']:.0f}% of tickers "
                               "anomalous."))
        if ts and ts["stale_pct"] >= 30:
            self.flags.append(("info",
                               f"{ts['stale_pct']:.0f}% of tickers are stale."))
        if ms_measured:
            s["market_structure"] = ms_pts
        else:
            unavailable["market_structure"] = "no dilution/turnover inputs"

        # --- Coverage (10): how much of the picture we got. ---
        have = sum([bool(d.get("onchain")), bool(d.get("coin")),
                    bool(d.get("chart30d")), bool(d.get("tickers")),
                    bool(d.get("pools")), bool(d.get("holders")),
                    bool(conc and not conc.get("error")),
                    bool(sol and not sol.get("error"))])
        s["coverage"] = min(10, round(have / 8 * 10))
        self._deduct("coverage", 10 - s["coverage"],
                     f"{have}/8 data sources obtained", coin_url)
        if "pools" in self.cg.key_locked or "token info" in self.cg.key_locked:
            self.flags.append(("info", "Pool detail / token info / CoinGecko top "
                                       "holders need a CoinGecko Analyst key "
                                       "(COINGECKO_API_KEY); the key-free signals "
                                       "above do not."))

        measured_max = sum(self.MAX_PTS[k] for k in s)
        raw = sum(s.values())
        total = round(raw / measured_max * 100) if measured_max else 0
        verdict = ("Worth a closer look" if total >= 75 else
                   "Proceed with caution" if total >= 50 else
                   "High risk" if total >= 25 else
                   "Avoid / insufficient data")
        self._scored = (s, total, verdict, unavailable, measured_max)
        return self._scored

    # -- report ---------------------------------------------------------------

    def memo(self):
        d = self.data
        coin = (d.get("coin") or {}).get("market_data") or {}
        sol = d.get("solana") or {}
        conc = d.get("concentration") or {}
        s, total, verdict, unavailable, measured_max = self.score()

        lines = [f"# Due-diligence memo: {self.name or self.query} "
                 f"({(self.symbol or '').upper()})", ""]
        breakdown = " · ".join(
            f"{k.replace('_', ' ').title()} {s[k]}/{self.MAX_PTS[k]}"
            for k in self.MAX_PTS if k in s)
        lines.append(f"**Verdict: {verdict} — {total}/100**  ({breakdown})")
        if unavailable:
            lines.append("")
            lines.append(f"> Scored on {measured_max}/100 measurable points, rescaled. "
                         "Not measured: " +
                         "; ".join(f"{k.replace('_', ' ')} ({v})"
                                   for k, v in unavailable.items()) + ".")
        lines += ["", "## Snapshot", ""]
        if d.get("onchain_locked"):
            lines.append("> CoinGecko onchain data for this mint needs an API key "
                         "(`COINGECKO_API_KEY`). Figures below come from the Solana "
                         "mint check only — rerun with a key, or pass the CoinGecko "
                         "id (e.g. `bonk`), for the full picture.")
            lines.append("")
        rows = [
            ("Price", fmt_usd(d.get("price"))),
            ("Market cap", fmt_usd(d.get("mcap"))),
            ("Fully diluted valuation", fmt_usd(d.get("fdv"))),
            ("FDV / market cap", f"{d['fdv_mcap_ratio']:.2f}x"
             if d.get("fdv_mcap_ratio") else "n/a"),
            ("Circulating share of total supply",
             f"{d['circ_pct']:.1f}%" if d.get("circ_pct") is not None else "n/a"),
            ("24h volume", fmt_usd(d.get("vol24"))),
            ("24h volume / market cap",
             f"{d['turnover'] * 100:.1f}%" if d.get("turnover") is not None else "n/a"),
            ("24h volume vs 30d median",
             f"{d['volume_vs_median']:.1f}x" if d.get("volume_vs_median") else "n/a"),
            ("24h change", fmt_pct(coin.get("price_change_percentage_24h"))),
            ("7d change", fmt_pct((coin.get("price_change_percentage_7d_in_currency")
                                   or {}).get("usd"))),
            ("30d change", fmt_pct((coin.get("price_change_percentage_30d_in_currency")
                                    or {}).get("usd"))),
            ("Distance from all-time high",
             fmt_pct(d.get("ath_distance_pct"))),
        ]
        if "vol30d" in d:
            rows += [
                ("30d volatility (annualised)", f"{d['vol30d']:.0f}%"),
                ("30d max drawdown", f"{d['maxdd30d']:.1f}%"),
                ("Recovery off 30d trough",
                 fmt_pct(d.get("recovery_pct"))),
                ("Worst single day (30d)", f"{d['worst_day30d']:.1f}%"),
            ]
        ts = d.get("ticker_stats")
        if ts:
            rows += [
                ("Markets / pairs (tickers)",
                 f"{ts['markets']} / {ts['pairs']}"),
                ("Median bid-ask spread",
                 f"{ts['median_spread_pct']:.2f}%"
                 if ts["median_spread_pct"] is not None else "n/a"),
                ("Top market share of volume",
                 f"{ts['top_market_share_pct']:.0f}%"
                 if ts["top_market_share_pct"] is not None else "n/a"),
            ]
        if sol and not sol.get("error"):
            rows += [
                ("Token program", sol.get("program") or "n/a"),
                ("Mint authority",
                 "LIVE — can mint more" if sol.get("mint_authority_live")
                 else "renounced"),
                ("Freeze authority",
                 "LIVE" if sol.get("freeze_authority_live") else "none"),
                ("Onchain supply",
                 f"{sol['supply']:,.2f}" if sol.get("supply") is not None else "n/a"),
            ]
        if conc and not conc.get("error"):
            rows += [
                ("Top 1 account share", f"{conc['top1_pct']:.1f}%"),
                ("Top 10 accounts share", f"{conc['top10_pct']:.1f}%"),
                ("Top 20 accounts share", f"{conc['top20_pct']:.1f}%"),
            ]
        lines += ["| Figure | Value |", "|---|---|"]
        lines += [f"| {k} | {v} |" for k, v in rows]
        lines.append("")

        if d.get("pools"):
            lines += ["## Top pools (liquidity)", ""]
            for p in d["pools"][:5]:
                a = p.get("attributes", {})
                lines.append(f"- {a.get('name', p.get('id'))}: "
                             f"reserve {fmt_usd(a.get('reserve_in_usd'))}, "
                             f"24h volume {fmt_usd((a.get('volume_usd') or {}).get('h24'))}")
            lines.append("")
        if conc and not conc.get("error"):
            lines += ["## Largest token accounts (Solana RPC)", "",
                      "_Usually exchange / pool wallets — read as an upper bound "
                      "on insider concentration._", ""]
            for h in conc["largest"]:
                lines.append(f"- `{h['address'][:12]}…`: {h['pct']:.2f}% of supply")
            lines.append("")
        if d.get("holders"):
            lines += ["## Top holders (CoinGecko)", ""]
            for h in d["holders"][:5]:
                a = h.get("attributes", {})
                lines.append(f"- `{a.get('address', '')[:12]}…`: "
                             f"{a.get('percentage', 'n/a')}% of supply")
            lines.append("")
        if d.get("comparables"):
            lines += ["## Same-category comparables", ""]
            for c in d["comparables"]:
                lines.append(f"- {c['symbol'].upper()}: {fmt_usd(c['price'])}, "
                             f"mcap {fmt_usd(c['market_cap'])}, 24h {fmt_pct(c['chg_24h'])}")
            lines.append("")

        lines += ["## Risk flags", ""]
        sev_rank = {"high": 0, "medium": 1, "info": 2}
        for sev, text in sorted(self.flags, key=lambda f: sev_rank[f[0]]):
            lines.append(f"- **{sev.upper()}** — {text}")
        if not self.flags:
            lines.append("- None found in the data pulled.")
        lines.append("")

        lines += ["## Why points were lost (audit trail)", ""]
        if self.deductions:
            lines += ["| Category | Points lost | Reason | Evidence |",
                      "|---|---:|---|---|"]
            for cat, lost, reason, ev in self.deductions:
                lines.append(f"| {cat.replace('_', ' ')} | {lost:g} | {reason} "
                             f"| [source]({ev}) |")
        else:
            lines.append("No deductions — full marks on every measured category.")
        lines += ["", "## Sources", ""]
        for label, url in self.sources:
            lines.append(f"- {label}: {url}")
        if self.mint:
            lines.append("- CoinGecko onchain API: "
                         f"https://api.coingecko.com/api/v3/onchain/networks/solana/tokens/{self.mint}")
        lines += ["",
                  f"_Generated by Long Tail DD Agent v{VERSION} · "
                  "Data by CoinGecko API · "
                  "Not financial advice — verify before acting._"]
        return "\n".join(lines)

    def as_json(self):
        d = self.data
        s, total, verdict, unavailable, measured_max = self.score()
        return {
            "query": self.query, "mint": self.mint, "coin_id": self.coin_id,
            "name": self.name, "symbol": self.symbol,
            "price_usd": d.get("price"), "market_cap_usd": d.get("mcap"),
            "fdv_usd": d.get("fdv"), "volume_24h_usd": d.get("vol24"),
            "signals": {
                "fdv_mcap_ratio": d.get("fdv_mcap_ratio"),
                "circulating_pct": d.get("circ_pct"),
                "turnover_24h": d.get("turnover"),
                "volume_vs_30d_median": d.get("volume_vs_median"),
                "ath_distance_pct": d.get("ath_distance_pct"),
                "volatility_30d_annualised_pct": d.get("vol30d"),
                "max_drawdown_30d_pct": d.get("maxdd30d"),
                "recovery_off_trough_pct": d.get("recovery_pct"),
                "worst_day_30d_pct": d.get("worst_day30d"),
                "ticker_stats": d.get("ticker_stats"),
                "holder_concentration": (
                    {k: v for k, v in (d.get("concentration") or {}).items()
                     if k != "largest"}
                    if d.get("concentration") and
                    not d["concentration"].get("error") else None),
                "solana": d.get("solana"),
            },
            "scores": s, "max_points": self.MAX_PTS,
            "measured_max": measured_max, "unavailable": unavailable,
            "total": total, "verdict": verdict,
            "deductions": [{"category": c, "points_lost": lost,
                            "reason": r, "evidence": ev}
                           for c, lost, r, ev in self.deductions],
            "flags": [{"severity": sev, "text": t} for sev, t in self.flags],
            "key_locked_endpoints": self.cg.key_locked,
            "sources": [{"label": l, "url": u} for l, u in self.sources],
        }


def run_one(query):
    agent = DueDiligence(query)
    agent.resolve()
    print(f"Resolving {query!r} ...", file=sys.stderr)
    agent.gather()
    return agent


def compare_table(agents):
    rows = []
    for a in agents:
        _, total, verdict, _, _ = a.score()
        d = a.data
        rows.append((total, a, verdict))
    rows.sort(key=lambda r: r[0], reverse=True)
    lines = ["# Watchlist scan — ranked", "",
             "| Rank | Token | Score | Verdict | Price | Mkt cap | 24h | "
             "30d max DD | Top-10 holders |",
             "|---:|---|---:|---|---|---|---|---|---|"]
    for i, (total, a, verdict) in enumerate(rows, 1):
        d = a.data
        coin = (d.get("coin") or {}).get("market_data") or {}
        conc = d.get("concentration") or {}
        lines.append(
            f"| {i} | {(a.symbol or a.query).upper()} | {total}/100 | {verdict} "
            f"| {fmt_usd(d.get('price'))} | {fmt_usd(d.get('mcap'))} "
            f"| {fmt_pct(coin.get('price_change_percentage_24h'))} "
            f"| {d['maxdd30d']:.1f}% " if "maxdd30d" in d else
            f"| {i} | {(a.symbol or a.query).upper()} | {total}/100 | {verdict} "
            f"| {fmt_usd(d.get('price'))} | {fmt_usd(d.get('mcap'))} "
            f"| {fmt_pct(coin.get('price_change_percentage_24h'))} | n/a ")
        lines[-1] += (f"| {conc['top10_pct']:.0f}% |"
                      if conc and not conc.get("error") else "| n/a |")
    lines += ["", "_Data by CoinGecko API · Not financial advice._"]
    return "\n".join(lines)


def main(argv):
    args = argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    as_json = "--json" in args
    out = args[args.index("--out") + 1] if "--out" in args else None
    json_out = (args[args.index("--json-out") + 1]
                if "--json-out" in args else None)
    alert_below = (int(args[args.index("--alert-below") + 1])
                   if "--alert-below" in args else None)
    queries = []
    if "--watchlist" in args:
        path = args[args.index("--watchlist") + 1]
        with open(path, encoding="utf-8") as f:
            queries += [ln.strip() for ln in f
                        if ln.strip() and not ln.strip().startswith("#")]
    skip = {"--json"}
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--out", "--json-out", "--alert-below", "--watchlist"):
            i += 2
            continue
        if a not in skip:
            queries.append(a)
        i += 1
    if not queries:
        print(__doc__)
        return 0

    agents = [run_one(q) for q in queries]
    if len(agents) == 1:
        a = agents[0]
        memo = a.memo()
        payload = a.as_json()
        text = json.dumps(payload, indent=2, ensure_ascii=False) \
            if as_json else memo
        if out:
            with open(out, "w", encoding="utf-8") as f:
                f.write(memo + "\n")
            print(f"Wrote {out}", file=sys.stderr)
        if json_out:
            with open(json_out, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
            print(f"Wrote {json_out}", file=sys.stderr)
        print(text)
    else:
        table = compare_table(agents)
        payload = [a.as_json() for a in agents]
        if out:
            with open(out, "w", encoding="utf-8") as f:
                f.write(table + "\n\n" +
                        "\n\n---\n\n".join(a.memo() for a in agents) + "\n")
            print(f"Wrote {out}", file=sys.stderr)
        if json_out:
            with open(json_out, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
            print(f"Wrote {json_out}", file=sys.stderr)
        print(json.dumps(payload, indent=2, ensure_ascii=False)
              if as_json else table)

    if alert_below is not None:
        below = [a for a in agents if a.score()[1] < alert_below]
        for a in below:
            print(f"ALERT: {(a.symbol or a.query).upper()} scored "
                  f"{a.score()[1]}/100 (< {alert_below}) — {a.score()[2]}",
                  file=sys.stderr)
        if below:
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
