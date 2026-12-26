# WeekEndFlightScanner

A configurable, automated flight discovery engine written in Python 3.12+ that finds both **weekend-friendly European getaways** and **deeply discounted all-week & worldwide deals**.

> **Primary Production Target — GitHub Actions (`--fetcher kiwi`):**
> This project runs in production on **GitHub Actions** ([`.github/workflows/daily_flights.yml`](.github/workflows/daily_flights.yml)) using **`--fetcher kiwi`**, because Google Flights blocks GitHub Actions' cloud/Azure IPs. **When planning or building new features, prioritize Kiwi mode and GitHub Actions compatibility first** (Google Flights SSR is secondary, for local residential-IP runs only).

It automatically discovers destinations from your home airport across free public data sources, scans configured travel windows across a rolling horizon (via **Kiwi GraphQL** plus cloud-safe direct airline fare fetchers for **Ryanair** and **easyJet**, or Google Flights SSR locally), pairs outbound/return legs and direct round-trips, benchmarks prices against **90-day historical medians**, tags **error fares / flash sales / price drops**, and writes structured JSON, Markdown, HTML, and optional Telegram digests.

All travel preferences live in TOML config files—nothing is hardcoded.

---

## Profiles Included

- **`config/tlv_europe.toml`** — **Europe Nonstop (6-month horizon, 2–7 nights):** Scans all days of the week (`all_week = true`), combines Kiwi one-ways + weekly direct round-trip probes on 15 major European hubs + direct Ryanair & easyJet fares, and outputs **two lists**:
  1. `deals` — Weekend-friendly trips (`≤ $300`, `≤ 1` vacation day) + top picks.
  2. `cheap_deals` — Uncapped all-week cheapest deals & biggest price drops (`≤ $150`, or `≥ 35%` below typical, or new exact-date low `≥ 20%` below typical, cap `$500`).
  - Saves history to `data/history/YYYY-MM-DD.json`, `full-YYYY-MM-DD.json`, and compact `minima-YYYY-MM-DD.json`.
- **`config/tlv_worldwide.toml`** — **Worldwide Dream Deals (9-month horizon, 5–14 nights, 1-stop allowed):** Direct round-trip Kiwi scan across 30 curated destinations (US East/West, Canada, Thailand, Japan, Bali, Vietnam, Dubai/Abu Dhabi, Maldives/Seychelles, Canary Islands, Iceland), flagging deals `≤ $550` or `≥ 35%` off typical (cap `$850`).
  - Saves history separately to `data/worldwide/history/YYYY-MM-DD.json` so Europe history stays untouched.

---

## What's New (Recent Upgrades)

- **Unified All-Week Discovery & 90-Day Price History (`254c2b4`, `2ee43f5`, `a7812c3`):**
  - Replaced narrow weekend-only queries with shared full-day `all_week = true` scanning and in-run query deduplication (`coverage.search_stats`).
  - Added compact `minima-YYYY-MM-DD.json` daily price snapshots with strict `comparison_scope` matching (`origin`, `currency`, `adults`, `cabin`, `baggage`, `max_stops`) and earlier-day history integrity checks.
  - Added Israeli workweek impact modeling (`vacation_days`, `leave_work_early`, `late_for_work`), exact/flexible/exceptional match classification, and `weekday_hub_checks` for legacy full-service hubs.
- **Route-Level Medians, Uncapped Cheap Deals, Direct Airlines & Worldwide Profile:**
  - Added **route + trip-length (`route_nights`) and route-level fallback medians** whenever exact-date history has `< 7` days, so new dates are benchmarked immediately.
  - Enriched every deal's `insights` JSON with `deal_tier` (`error_fare`, `flash_sale`, `price_drop`), `baseline_source`, `median`, `discount_pct`, `savings_amount`, `prev_price`, `price_delta`, and `is_new_drop`.
  - Added cloud-safe direct airline fare fetchers (**Ryanair FareFinder v4** and **easyJet RoutePricing v3**) merged with Kiwi, keeping the cheaper verified fare per flight.
  - Added direct Kiwi `returnItineraries` scanning (`rt_only` / `rt_sample_nights` / `rt_step_days`), `config/tlv_worldwide.toml`, and `--delta-only` Telegram alerts (sends only newly dropped cheap deals).

---

## Quickstart (Local)

### 1. Install (Python 3.12+)
```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

### 2. Verify tests and linter
```bash
.venv/bin/pytest -q
.venv/bin/ruff check src tests
```

### 3. Run a discovery scan
```bash
# Quick dry run (Phase 1 route discovery + task count only)
.venv/bin/flight-engine run --config config/tlv_europe.toml --dry-run
.venv/bin/flight-engine run --config config/tlv_worldwide.toml --dry-run

# Capped live smoke test (skips writing data/ history)
.venv/bin/flight-engine run --config config/tlv_europe.toml --fetcher kiwi --max-weekends 1 --max-tasks 10 --no-telegram
.venv/bin/flight-engine run --config config/tlv_worldwide.toml --fetcher kiwi --max-weekends 1 --max-tasks 10 --no-telegram

# Full cloud-safe scan via Kiwi GraphQL + direct airline fetchers
.venv/bin/flight-engine run --config config/tlv_europe.toml --fetcher kiwi --no-telegram
.venv/bin/flight-engine run --config config/tlv_worldwide.toml --fetcher kiwi --no-telegram

# Delta-only Telegram run (stays silent unless new price drops appear)
.venv/bin/flight-engine run --config config/tlv_europe.toml --fetcher kiwi --delta-only
```

> **macOS tip:** For long local scans, prefix with `caffeinate -i` so closing the lid does not pause the script.

Reports are written to `reports/YYYY-MM-DD.{md,html}` (or `reports/worldwide/`). Uncapped runs with `save_history = true` also save `routes_cache.json`, `history/YYYY-MM-DD.json` (`deals` + `cheap_deals`), `history/full-YYYY-MM-DD.json` (every offer found), and compact `history/minima-YYYY-MM-DD.json`.

---

## CLI Controls

Invoke via `.venv/bin/flight-engine run ...` or `.venv/bin/python -m flight_engine run ...`:

| Flag | Default | Description |
|---|---|---|
| `--config PATH` | *(required)* | Path to your travel profile TOML (e.g. `config/tlv_europe.toml`, `config/tlv_worldwide.toml`). |
| `--baggage-rules PATH` | `config/baggage_rules.toml` | Per-carrier personal-item and cabin-trolley fee rules. |
| `--fetcher {google,kiwi,both}` | *(from profile)* | Phase-2 pricing source: `kiwi` (cloud-safe, GitHub Actions default), `google` (residential IP only), or `both`. |
| `--dry-run` | `false` | Run Phase 1 route discovery and Phase 1.5 task planning only (zero Phase-2 queries). |
| `--max-weekends N` | *(none)* | Limit scan to the first `N` rolling weekends (`N >= 1`). Skips writing `data/` cache/history. |
| `--max-tasks N` | *(none)* | Cap total Phase-2 HTTP tasks to `N` (`N >= 1`). Skips writing `data/` cache/history and direct airline bulk fetches. |
| `--no-telegram` | `false` | Write local Markdown/HTML reports only; do not send Telegram messages. |
| `--delta-only` | `false` | Telegram only: send only newly dropped cheap deals (`is_new_drop = true`); stay silent if none. |
| `-v`, `--verbose` | `false` | Enable `DEBUG` logging. |

---

## Configuration Controls (`config/*.toml`)

All fields are strictly validated by Pydantic (`extra="forbid"`—misspelled keys fail immediately at startup).

### Core Trip, Geography & Deal Thresholds
| Key | Example | Description |
|---|---|---|
| `name` / `origin` | `"tlv-europe-weekends"` / `"TLV"` | Profile identifier and 3-letter IATA origin airport. |
| `regions` / `include_countries` / `exclude_countries` | `["EU"]` / `["CY", "GE"]` / `["IL"]` | Geographic filters. Leave `regions = []` and `include_countries = []` for worldwide profiles. |
| `horizon_months` | `6` (Europe) / `9` (Worldwide) | Rolling search horizon (`1..11` months). |
| `all_week` | `true` | Enable shared full-day scanning, 90-day history comparison, and `cheap_deals` ranking. |
| `min_nights` / `max_nights` | `2..7` (Europe) / `5..14` (Worldwide) | Eligible trip-length range for cheap/exceptional deal detection. |
| `adults` / `cabin` / `max_stops` | `1` / `"economy"` / `0` or `1` | Passenger count (`1..9`), cabin class, and max stops (`0..2`). |
| `preferred_budget` / `max_budget` | `300.0` / `350.0` | Target and ceiling round-trip budget for standard weekend ranking. |
| `exceptional_price` / `exceptional_budget` | `150.0` / `500.0` | Absolute steal threshold and hard ceiling for cheap/exceptional deals. |
| `exceptional_discount_pct` / `new_low_discount_pct` | `35.0` / `20.0` | Discount `%` below median required for `discount` and exact-date `new_low` triggers. |
| `top_deals_limit` / `cheap_deals_limit` | `25` / `30` | Max deals in `deals` and in the uncapped `cheap_deals` list (`0` disables `cheap_deals`). |
| `max_deals_per_destination` / `max_deals_per_weekend` | `2` / `3` | Diversity caps per metro and per weekend (`0` disables). |
| `direct_airlines` | `["ryanair", "easyjet"]` | Cloud-safe direct airline fare fetchers merged with Kiwi (1-adult economy only). |
| `legacy_rt_hubs` / `rt_sample_nights` / `rt_step_days` / `rt_only` | `["FRA", ...]` / `[3, 5]` / `7` / `false` | Controls direct Kiwi `returnItineraries` scanning (`rt_only = true` scans `seed_airports` round-trip only). |
| `save_history` / `data_dir` / `report_dir` | `true` / `"data"` / `"reports"` | Option B JSON persistence paths (use separate `data_dir` per profile, e.g. `data/worldwide`). |
| `[[blackout_dates]]` / `[metro_groups]` / `[[patterns]]` | *(see TOML)* | Inclusive blackout date ranges, multi-airport metro groups, and optional weekend travel patterns (`patterns = []` allowed when `all_week = true`). |

---

## Cloud Deployment (GitHub Actions + AI Agent / Telegram)

The workflow in [`.github/workflows/daily_flights.yml`](.github/workflows/daily_flights.yml) is triggered via **`workflow_dispatch`** (ideal for an external AI agent or manual runs) with three inputs:

- `profile`: `europe` (default), `worldwide`, or `both`
- `delta_only`: `false` (default, full Telegram digest) or `true` (only alert on new price drops)
- `max_weekends`: leave blank for a full uncapped run, or set a positive integer for a quick test

### Repository Secrets (for Telegram)
In **Settings → Secrets and variables → Actions**:
- `TELEGRAM_BOT_TOKEN` — your `@BotFather` token
- `TELEGRAM_CHAT_ID` — your numeric chat ID

### Reading Results Programmatically (AI Agent)
- **Europe:** `data/history/YYYY-MM-DD.json` (`deals` for weekend-friendly trips, `cheap_deals` for uncapped all-week cheap deals).
- **Worldwide:** `data/worldwide/history/YYYY-MM-DD.json` (`deals` for cheapest 5–14 night 1-stop trips).
- Each deal's `insights` object includes `match`, `deal_tier`, `exceptional_reason`, `baseline_source`, `median`, `discount_pct`, `savings_amount`, `prev_price`, `price_delta`, `is_new_drop`, and `vacation_days`.
