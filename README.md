# Long-Tail Scout 🛰️

**An autonomous scout agent that triages long-tail Solana tokens — so you don't have to
doom-scroll pool explorers.**

Long-Tail Scout pulls live Solana pool data from the **CoinGecko Onchain API**, scores every
candidate token with a transparent, deterministic formula (0–100), flags the risky ones, and
publishes a ranked shortlist as a static dashboard.

> Built for the **Long Tail Hackathon** — Superteam × CoinGecko, 1–15 December 2026.
> Track fit: *Analytics, data & media* / *AI agents* (an agent that researches live
> CoinGecko data and acts on it by producing a ranked, risk-flagged briefing).

---

## The problem

Thousands of new pools appear on Solana every day. A handful are genuine early
opportunities; most are illiquid, one-sided, or gone within the hour. Triage is manual,
slow, and biased toward whatever is loudest on social media. There is no quick,
explainable way to answer: *"Of everything moving on Solana right now, what deserves a
closer look — and what should I avoid?"*

Long-Tail Scout answers that with data instead of hype: every score can be traced back to
the pool's liquidity, volume, transaction flow, momentum and trader count, and every risk
flag states exactly why a token was penalised.

## What it does

1. **Scans** — the agent queries CoinGecko's Solana onchain feeds for trending pools,
   brand-new pools, and the highest-volume pools.
2. **Scores** — each candidate's base token is scored 0–100 (formula below) and assigned
   explicit risk flags.
3. **Publishes** — the top 30 land in `docs/data.json` and are rendered by a zero-build
   static dashboard (`docs/index.html`, GitHub-Pages-ready).

## How it uses the CoinGecko API

All data comes from the CoinGecko Pro API (Analyst plan), base URL
`https://pro-api.coingecko.com/api/v3`, authenticated with the `x-cg-pro-api-key` header:

| Endpoint | Used for |
| --- | --- |
| `GET /ping` | connectivity / key check |
| `GET /onchain/networks/solana/trending_pools` (pages 1–2) | what's hot right now |
| `GET /onchain/networks/solana/new_pools` | freshest pools (and freshest risks) |
| `GET /onchain/networks/solana/pools?sort=h24_volume_usd_desc` | where the money actually is |

Pool payloads provide reserves (`reserve_in_usd`), per-window `volume_usd`, per-window
`transactions` (buys, sells, unique traders), `price_change_percentage`, `pool_created_at`
and FDV — everything the scoring formula needs, with token metadata joined from the
`include=base_token,quote_token` response.

## Live mode

The dashboard (`docs/index.html`) has two data paths:

1. **Snapshot (instant load)** — the page first renders `docs/data.json`, produced
   server-side by `agent.py` using the **CoinGecko Pro API** (Analyst plan). This is the
   ranked shortlist of record.
2. **Semi-live refresh (in-browser)** — every **60 seconds** the page re-fetches the same
   four Solana feeds from CoinGecko's **public GeckoTerminal API**
   (`api.geckoterminal.com`, no API key required, CORS-open) and **recomputes the scores
   in the browser** with a JavaScript port of the exact scoring formula in `agent.py`
   (verified to produce identical rankings on identical inputs). A pulsing **LIVE** badge
   and last-updated clock show when live data is on screen; if a refresh fails (rate
   limit, network), the page keeps the last good data, marks itself as snapshot mode,
   and retries on the next cycle — it never blanks.

**Why the Pro key stays server-side:** the CoinGecko Pro API key must never be embedded
in front-end code or a public repo — a leaked key can be revoked and would disqualify
the entry. So the browser only ever talks to the keyless public API, while the Pro key
is used exclusively by `agent.py` on the server (read from an env var or a git-ignored
local file).

## How it uses Solana

Solana is both the **subject** and the **chain**: every candidate is a Solana pool/token
pair (Raydium, PumpSwap, Meteora, Orca, …), identified by its Solana pool and mint
addresses, which the dashboard displays so any entry can be verified on a Solana explorer.
The scout's universe is deliberately the Solana *long tail* — pools whose base token is
SOL, USDC, USDT or another major are excluded from ranking.

## Scoring methodology (0–100)

| Component | Points | Rule |
| --- | --- | --- |
| Liquidity | 0–25 | log₁₀ scale of pool reserves: $1k → 0, $1M → 25 |
| Volume | 0–20 | log₁₀ scale of 24h volume: $10k → 0, $10M → 20 |
| Flow balance | 0–20 | buy share of 24h transactions; peaks at 55% buys, linearly to 0 at 10% / 100% |
| Momentum | 0–20 | blend of 1h + 6h price change: −50% → 0, 0% → 10, +50% → 20 (clamped) |
| Activity | 0–15 | log₁₀ scale of unique traders (24h): 10 → 0, 10k → 15 |

**Risk penalties** (each also shown as a flag on the dashboard):

| Flag | Condition | Penalty |
| --- | --- | --- |
| `very_low_liquidity` | reserves < $10k | −20 |
| `low_liquidity` | reserves $10k–$50k | −10 |
| `one_sided_flow` | buys > 90% or < 10% of 24h transactions | −15 |
| `brand_new_pool` | pool < 1 hour old | −15 |
| `new_pool` | pool < 24 hours old | −10 |
| `extreme_volatility` | \|1h price change\| > 100% | −10 |
| `low_activity` | < 50 transactions in 24h | −10 |

Final score = clamp(base − penalties, 0, 100). The formula is deterministic and fully
documented in `agent.py` — same input, same score, no black box.

## Run it

```bash
# 1. Provide your CoinGecko Pro API key (never commit it!)
export COINGECKO_API_KEY="CG-..."          # or place it in ../coingecko_key.txt
                                           # or point COINGECKO_KEY_FILE at a file

# 2. Run the scout agent (Python 3, stdlib only)
python3 agent.py                           # writes docs/data.json

# 3. View the dashboard
cd docs && python3 -m http.server 8000     # then open http://localhost:8000
```

Re-running `agent.py` refreshes the ranking with the latest onchain data. Schedule it
(cron, GitHub Actions, …) and the dashboard stays current on its own.

## Project layout

```
scout/
├── agent.py        # the scout agent (fetch → score → publish)
├── docs/
│   ├── index.html  # static dashboard (single file, no build step)
│   └── data.json   # latest ranked shortlist, generated by agent.py
├── .gitignore      # keeps API keys / env files out of git
└── README.md
```

## Hackathon context

- **Event:** Long Tail — a Solana hackathon by **Superteam** and **CoinGecko API**
  (1–15 December 2026), submissions via Superteam Earn.
- **Prizes:** $25,000 USDC across four tracks, five winners per track.
- **This entry:** Long-Tail Scout — live CoinGecko data in, an explainable Solana
  long-tail ranking out.

*Scores are a research/triage aid, not financial advice. Data © CoinGecko.*
