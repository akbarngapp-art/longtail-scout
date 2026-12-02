#!/usr/bin/env python3
"""
Long-Tail Scout — agent.py

A small "scout agent" that triages long-tail Solana tokens using the
CoinGecko Onchain API (Analyst plan, Pro API).

It pulls candidate pools from three Solana feeds:

  * GET /onchain/networks/solana/trending_pools          (pages 1-2)
  * GET /onchain/networks/solana/new_pools               (page 1)
  * GET /onchain/networks/solana/pools?sort=h24_volume_usd_desc  (page 1)

...then scores every candidate token 0-100 with a fully transparent,
deterministic formula (see score_pool below and the README), applies
risk penalties, and writes a ranked shortlist to docs/data.json for
the static dashboard in docs/index.html.

API key handling: the CoinGecko Pro API key is read from the
COINGECKO_API_KEY environment variable, or from the file named by
COINGECKO_KEY_FILE, or (by default) from ../coingecko_key.txt relative
to this script (a local, git-ignored file). The key is NEVER written
to any output.

Stdlib only (urllib). Run:  python3 agent.py
"""

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE_URL = "https://pro-api.coingecko.com/api/v3"
NETWORK = "solana"
TOP_N = 30

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUT_PATH = os.path.join(HERE, "docs", "data.json")
DEFAULT_KEY_FILE = os.path.join(HERE, "..", "coingecko_key.txt")

# Well-known majors / stables on Solana. When one of these is the *base*
# token of a pool it is not a long-tail candidate, so the pool is skipped.
MAJOR_BASE_TOKENS = {
    "So11111111111111111111111111111111111111112",   # wrapped SOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs",  # wETH (Wormhole)
    "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh",  # WBTC (Wormhole)
}


# --------------------------------------------------------------------------
# API access
# --------------------------------------------------------------------------

def load_api_key():
    key = os.environ.get("COINGECKO_API_KEY", "").strip()
    if key:
        return key
    key_file = os.environ.get("COINGECKO_KEY_FILE", DEFAULT_KEY_FILE)
    try:
        with open(key_file, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def api_get(path, api_key, retries=2):
    """GET a Pro API path; returns parsed JSON or None on failure."""
    url = BASE_URL + path
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url,
            headers={"x-cg-pro-api-key": api_key, "accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            # 429 (rate limit) is worth one backoff; other errors are final.
            if exc.code == 429 and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            print(f"  ! HTTP {exc.code} for {path}", file=sys.stderr)
            return None
        except Exception as exc:  # network hiccups etc.
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            print(f"  ! {exc} for {path}", file=sys.stderr)
            return None
    return None


def fetch_feed(path, api_key, source_name, candidates):
    """Fetch one pool feed and merge its pools into `candidates`."""
    payload = api_get(path, api_key)
    if not payload:
        return 0
    tokens = {}
    for inc in payload.get("included", []):
        if inc.get("type") == "token":
            tokens[inc["id"]] = inc.get("attributes", {})
    added = 0
    for pool in payload.get("data", []):
        attrs = pool.get("attributes", {})
        address = attrs.get("address")
        if not address:
            continue
        entry = candidates.setdefault(address, {"pool": pool, "sources": set()})
        entry["sources"].add(source_name)
        # Prefer a copy of the pool object that came with token includes.
        if "included_tokens" not in entry:
            rel = pool.get("relationships", {})
            base_id = rel.get("base_token", {}).get("data", {}).get("id")
            if base_id in tokens:
                entry["included_tokens"] = tokens
                entry["base_token_id"] = base_id
        added += 1
    return added


# --------------------------------------------------------------------------
# Scoring — transparent formula, max 100 points before penalties.
#
#   liquidity   0-25  log10 scale of pool reserves:  $1k -> 0,  $1M -> 25
#   volume      0-20  log10 scale of 24h volume:     $10k -> 0, $10M -> 20
#   flow        0-20  buy-share of 24h transactions; peaks at 55% buys,
#                     falling linearly to 0 at 10% / 100% buys
#   momentum    0-20  blend of 1h and 6h price change %:
#                     -50% -> 0, 0% -> 10, +50% -> 20 (clamped)
#   activity    0-15  log10 scale of unique traders in 24h: 10 -> 0, 10k -> 15
#
# Risk penalties (also surfaced as flags on the dashboard):
#   reserve < $10k                    "very_low_liquidity"   -20
#   $10k <= reserve < $50k            "low_liquidity"        -10
#   buy share > 90% or < 10% (24h)    "one_sided_flow"       -15
#   pool younger than 1 hour          "brand_new_pool"       -15
#   pool younger than 24 hours        "new_pool"             -10
#   |1h price change| > 100%          "extreme_volatility"   -10
#   fewer than 50 transactions (24h)  "low_activity"         -10
#
# Final score = clamp(base - penalties, 0, 100).
# --------------------------------------------------------------------------

def _f(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _log_scale(value, lo, hi, points):
    """Map value on a log10 scale between lo..hi onto 0..points."""
    if value <= lo:
        return 0.0
    if value >= hi:
        return float(points)
    return points * (math.log10(value) - math.log10(lo)) / (math.log10(hi) - math.log10(lo))


def score_pool(attrs, now_ts):
    a = attrs
    reserve = _f(a.get("reserve_in_usd"))
    vol24 = _f(a.get("volume_usd", {}).get("h24"))
    tx24 = a.get("transactions", {}).get("h24", {})
    buys = int(tx24.get("buys", 0) or 0)
    sells = int(tx24.get("sells", 0) or 0)
    traders = int(tx24.get("unique_traders", 0) or 0)
    total_tx = buys + sells
    buy_share = (buys / total_tx) if total_tx else 0.0

    changes = a.get("price_change_percentage", {})
    chg_h1 = _f(changes.get("h1"))
    chg_h6 = _f(changes.get("h6"))

    liquidity_pts = _log_scale(reserve, 1_000, 1_000_000, 25)
    volume_pts = _log_scale(vol24, 10_000, 10_000_000, 20)
    flow_pts = 20 * max(0.0, 1.0 - abs(buy_share - 0.55) / 0.45)
    momentum_raw = 0.5 * chg_h1 + 0.5 * chg_h6
    momentum_pts = 10 + max(-50.0, min(50.0, momentum_raw)) / 5.0
    activity_pts = _log_scale(traders, 10, 10_000, 15)

    base = liquidity_pts + volume_pts + flow_pts + momentum_pts + activity_pts

    flags = []
    penalties = 0.0

    if reserve < 10_000:
        flags.append("very_low_liquidity")
        penalties += 20
    elif reserve < 50_000:
        flags.append("low_liquidity")
        penalties += 10

    if total_tx and (buy_share > 0.90 or buy_share < 0.10):
        flags.append("one_sided_flow")
        penalties += 15

    created_ts = None
    created_raw = a.get("pool_created_at")
    if created_raw:
        try:
            created_ts = datetime.strptime(
                created_raw, "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            created_ts = None
    age_hours = ((now_ts - created_ts) / 3600.0) if created_ts else None
    if age_hours is not None:
        if age_hours < 1:
            flags.append("brand_new_pool")
            penalties += 15
        elif age_hours < 24:
            flags.append("new_pool")
            penalties += 10

    if abs(chg_h1) > 100:
        flags.append("extreme_volatility")
        penalties += 10

    if total_tx < 50:
        flags.append("low_activity")
        penalties += 10

    score = max(0.0, min(100.0, base - penalties))

    breakdown = {
        "liquidity": round(liquidity_pts, 1),
        "volume": round(volume_pts, 1),
        "flow": round(flow_pts, 1),
        "momentum": round(momentum_pts, 1),
        "activity": round(activity_pts, 1),
        "penalties": round(-penalties, 1),
    }
    return score, breakdown, flags, {
        "reserve_usd": reserve,
        "volume_24h_usd": vol24,
        "buys_24h": buys,
        "sells_24h": sells,
        "unique_traders_24h": traders,
        "buy_share_24h": round(buy_share, 3),
        "age_hours": round(age_hours, 1) if age_hours is not None else None,
    }


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    api_key = load_api_key()
    if not api_key:
        print("ERROR: no CoinGecko API key found "
              "(set COINGECKO_API_KEY or COINGECKO_KEY_FILE).", file=sys.stderr)
        return 1

    feeds = [
        (f"/onchain/networks/{NETWORK}/trending_pools?include=base_token,quote_token&page=1", "trending"),
        (f"/onchain/networks/{NETWORK}/trending_pools?include=base_token,quote_token&page=2", "trending"),
        (f"/onchain/networks/{NETWORK}/new_pools?include=base_token,quote_token&page=1", "new_pools"),
        (f"/onchain/networks/{NETWORK}/pools?sort=h24_volume_usd_desc&include=base_token,quote_token&page=1", "top_volume"),
    ]

    candidates = {}
    for path, name in feeds:
        n = fetch_feed(path, api_key, name, candidates)
        print(f"feed {name}: {n} pools")
        time.sleep(0.3)  # be polite to the API

    now = datetime.now(timezone.utc)
    now_ts = now.timestamp()
    results = []
    skipped_majors = 0

    for pool_address, entry in candidates.items():
        pool = entry["pool"]
        attrs = pool.get("attributes", {})
        rel = pool.get("relationships", {})

        tokens = entry.get("included_tokens", {})
        base_id = entry.get("base_token_id") or rel.get("base_token", {}).get("data", {}).get("id", "")
        base_attrs = tokens.get(base_id, {})
        token_address = base_attrs.get("address") or base_id.replace(f"{NETWORK}_", "")

        if token_address in MAJOR_BASE_TOKENS:
            skipped_majors += 1
            continue

        # Fall back to parsing the pool name "TOKEN / SOL" if token
        # metadata was not included with this copy of the pool.
        pool_name = attrs.get("name", "")
        name_fallback = pool_name.split("/")[0].strip() if pool_name else ""
        token_name = base_attrs.get("name") or name_fallback or "Unknown"
        token_symbol = base_attrs.get("symbol") or name_fallback or "?"

        score, breakdown, flags, raw = score_pool(attrs, now_ts)
        changes = attrs.get("price_change_percentage", {})

        results.append({
            "token_name": token_name,
            "token_symbol": token_symbol,
            "token_address": token_address,
            "pool_address": pool_address,
            "dex": rel.get("dex", {}).get("data", {}).get("id"),
            "price_usd": _f(attrs.get("base_token_price_usd")),
            "liquidity_usd": round(raw["reserve_usd"], 2),
            "volume_24h_usd": round(raw["volume_24h_usd"], 2),
            "fdv_usd": round(_f(attrs.get("fdv_usd")), 2),
            "price_change": {
                "h1_pct": _f(changes.get("h1")),
                "h6_pct": _f(changes.get("h6")),
                "h24_pct": _f(changes.get("h24")),
            },
            "buys_24h": raw["buys_24h"],
            "sells_24h": raw["sells_24h"],
            "unique_traders_24h": raw["unique_traders_24h"],
            "buy_share_24h": raw["buy_share_24h"],
            "pool_created_at": attrs.get("pool_created_at"),
            "pool_age_hours": raw["age_hours"],
            "sources": sorted(entry["sources"]),
            "score": round(score, 1),
            "score_breakdown": breakdown,
            "risk_flags": flags,
        })

    results.sort(key=lambda r: r["score"], reverse=True)
    top = results[:TOP_N]
    for i, r in enumerate(top, start=1):
        r["rank"] = i

    output = {
        "project": "Long-Tail Scout",
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "network": NETWORK,
        "candidate_pools_seen": len(candidates),
        "major_pools_skipped": skipped_majors,
        "tokens_ranked": len(top),
        "methodology": (
            "Score 0-100 = liquidity (0-25, log scale of pool reserves $1k-$1M) "
            "+ volume (0-20, log scale of 24h volume $10k-$10M) "
            "+ flow balance (0-20, peaks at 55% buys over 24h) "
            "+ momentum (0-20, blend of 1h/6h price change, -50%..+50%) "
            "+ activity (0-15, log scale of unique traders in 24h, 10-10k), "
            "minus risk penalties: very low liquidity -20, low liquidity -10, "
            "one-sided flow -15, brand-new pool (<1h) -15, new pool (<24h) -10, "
            "extreme 1h volatility (>100%) -10, low activity (<50 tx/24h) -10. "
            "Candidates come from CoinGecko Solana trending pools, new pools, "
            "and top-volume pools; pools whose base token is SOL/USDC/USDT or "
            "another major are excluded."
        ),
        "data_sources": [
            "GET /onchain/networks/solana/trending_pools",
            "GET /onchain/networks/solana/new_pools",
            "GET /onchain/networks/solana/pools?sort=h24_volume_usd_desc",
        ],
        "tokens": top,
    }

    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(output, fh, indent=2)

    print(f"\nwrote {OUTPUT_PATH}")
    print(f"candidates: {len(candidates)} pools, {skipped_majors} majors skipped, "
          f"{len(top)} tokens ranked")
    for r in top[:5]:
        print(f"  #{r['rank']} {r['token_symbol']} score={r['score']} "
              f"liq=${r['liquidity_usd']:,.0f} vol24=${r['volume_24h_usd']:,.0f} "
              f"flags={','.join(r['risk_flags']) or '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
