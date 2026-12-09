# WeekEndFlightScanner

A configurable, automated weekend flight discovery engine written in Python 3.12+.

> **Primary Production Target — GitHub Actions (`--fetcher kiwi`):**
> This project runs in production on **GitHub Actions** ([`.github/workflows/daily_flights.yml`](.github/workflows/daily_flights.yml)) using **`--fetcher kiwi`**, because Google Flights blocks GitHub Actions' cloud/Azure IPs. **When planning or building new features, prioritize Kiwi mode and GitHub Actions compatibility first** (Google Flights SSR is secondary, for local residential-IP runs only).

It automatically discovers nonstop destinations from your home airport across free public data sources, scans every configured weekend travel pattern across a rolling horizon (via **Kiwi GraphQL** in GitHub Actions, or Google Flights public SSR locally), combines outbound and return legs (including mixed airlines and multi-airport cities), verifies live fares and Google Flights booking links, and sends a daily **Deals Report + Search Coverage Report** to **Telegram** and local Markdown/HTML files.

All travel preferences live in TOML config files—nothing is hardcoded.

---

## Quickstart (Local)

### 1. Install (Python 3.12+)
```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

### 2. Verify tests and linter
```bash
.venv/bin/pytest -v
.venv/bin/ruff check src tests
```

### 3. Run a discovery scan
```bash
# Quick dry run (Phase 1 route discovery + task count only, ~2 seconds)
.venv/bin/flight-engine run --config config/tlv_europe.toml --dry-run

# Full-5-month cloud-safe scan via Kiwi GraphQL (5-airport batches + auto-split on cap, ~15-25 min)
.venv/bin/flight-engine run --config config/tlv_europe.toml --fetcher kiwi --no-telegram

# Fast live smoke test with Google Flights SSR (1 weekend, 50 queries, ~80 seconds)
.venv/bin/flight-engine run --config config/tlv_europe.toml --fetcher google --max-weekends 1 --max-tasks 50 --no-telegram

# Run BOTH Kiwi + Google Flights locally (combines coverage and keeps the cheaper direct fare)
.venv/bin/flight-engine run --config config/tlv_europe.toml --fetcher both --max-weekends 2 --no-telegram
```

> **macOS tip:** For long local scans, prefix with `caffeinate -i` so closing the lid does not pause the script:
> ```bash
> caffeinate -i .venv/bin/flight-engine run --config config/tlv_europe.toml --max-weekends 2 --no-telegram
> ```

Reports are written to `reports/YYYY-MM-DD.md`. Uncapped runs with `save_history = true` also save `data/routes_cache.json`, `data/history/YYYY-MM-DD.json` (top deals), and `data/history/full-YYYY-MM-DD.json` (every offer found).

---

## CLI Controls

Invoke via `.venv/bin/flight-engine run ...` or `.venv/bin/python -m flight_engine run ...`:

| Flag | Default | Description |
|---|---|---|
| `--config PATH` | *(required)* | Path to your travel profile TOML (e.g. `config/tlv_europe.toml`). |
| `--baggage-rules PATH` | `config/baggage_rules.toml` | Per-carrier personal-item and cabin-trolley fee rules. |
| `--fetcher {google,kiwi,both}` | *(from profile)* | Choose Phase-2 pricing source: `google` (airline-direct prices, residential IP), `kiwi` (batched explicit airports + auto-split on Kiwi's 50-result cap, ~15–25 min for 5 months, works on GitHub Actions), or `both` (merges both and keeps the cheaper price per flight). |
| `--dry-run` | `false` | Run Phase 1 route discovery and Phase 1.5 task planning only (zero Phase-2 queries). |
| `--max-weekends N` | *(none)* | Limit scan to the first `N` rolling weekends (`N >= 1`). Skips writing `data/` cache/history. |
| `--max-tasks N` | *(none)* | Cap total Phase-2 Google Flights queries to `N` (`N >= 1`). Skips writing `data/` cache/history. |
| `--no-telegram` | `false` | Write local Markdown report only; do not send Telegram messages. |
| `-v`, `--verbose` | `false` | Enable `DEBUG` logging. |

---

## Configuration Controls (`config/tlv_europe.toml`)

All fields are strictly validated by Pydantic (`extra="forbid"`—misspelled keys fail immediately at startup).

### Core Trip & Geography
| Key | Example | Description |
|---|---|---|
| `name` | `"tlv-europe-weekends"` | Profile identifier shown in reports. |
| `origin` | `"TLV"` | 3-letter IATA origin airport. |
| `regions` | `["EU"]` | Supported region filter (`"EU"`). Leave `[]` with `include_countries = []` to allow all non-excluded countries. |
| `include_countries` | `["CY", "GE", "AZ", "AM"]` | Additional ISO-2 country codes to include beyond `regions`. |
| `exclude_countries` | `["IL"]` | ISO-2 country codes to always exclude. |
| `horizon_months` | `5` | Rolling search horizon (`1..11` months). |
| `adults` | `1` | Number of adult passengers (`1..9`). |
| `cabin` | `"economy"` | `"economy"`, `"premium-economy"`, `"business"`, or `"first"`. |
| `max_stops` | `0` | `0` = nonstop only (`0..2`). |

### Budget, Baggage & Ranking
| Key | Example | Description |
|---|---|---|
| `currency` | `"USD"` | 3-letter ISO currency code; verified per quote against Google's embedded `price_token`. |
| `preferred_budget` | `300.0` | Target round-trip budget (receives a ranking bonus). |
| `max_budget` | `350.0` | Hard ceiling; trips above this are excluded. |
| `baggage` | `"personal_item"` | `"personal_item"` (base fare) or `"cabin_bag"` (adds carrier trolley fees from `config/baggage_rules.toml` when `currency = "USD"`). |
| `allow_mixed_airlines` | `true` | Permit different airlines for outbound and return legs. |
| `allow_same_city_airports` | `true` | Permit arriving at one metro airport and departing another (e.g. `LHR` + `LTN`). |
| `tolerance_minutes` | `120` | Flexibility around pattern departure/arrival boundaries (`0..360` min). |
| `price_weight` / `time_weight` | `0.55` / `0.45` | Ranking balance between lower price and more usable hours at the destination. |
| `top_deals_limit` | `25` | Maximum deals included in reports (`1..100`). |
| `max_deals_per_destination` | `2` | Maximum deals per destination metro in the top list (`1..20`, or `0` for unlimited) so reports show a wider variety of cities. |
| `max_deals_per_weekend` | `3` | Maximum cheapest deals kept per weekend in chronological order (`1..20`, or `0` for global ranking) so near dates are not crowded out by cheap far-off ones. |
| `[[blackout_dates]]` | `start = "2027-01-14"`, `end = "2027-01-24"` | Optional list of inclusive date ranges (`start <= end`); any trip overlapping a blackout range is excluded. |

### Storage Mode (Option B vs Option A) & Fetcher
| Key | Example | Description |
|---|---|---|
| `fetcher` | `"google"` | Default Phase-2 fetcher (`"google"`, `"kiwi"`, or `"both"`). Can be overridden via `--fetcher`. |
| `save_history` | `true` | `true` = **Option B** (atomic JSON files in `data/`); `false` = **Option A** (pure stateless no-op). |
| `data_dir` | `"data"` | Directory for `routes_cache.json`, `history/YYYY-MM-DD.json`, and `history/full-YYYY-MM-DD.json`. |
| `report_dir` | `"reports"` | Directory for daily `YYYY-MM-DD.md` reports. |
| `negative_cache_days` | `7` | Days before an empty `(airport, weekday)` cache entry expires and is re-checked (`1..30`). |

### Rate Limiting (`[rate_limit]`)
| Key | Default | Description |
|---|---|---|
| `concurrency` | `3` | Concurrent async workers (`1..10`). |
| `min_interval_seconds` | `1.4` | Minimum delay between dispatched Google SSR requests (`>= 0.1`). |
| `jitter_seconds` | `0.5` | Random extra delay `0..jitter_seconds` per request. |
| `cooldown_seconds` | `180.0` | Global pause across all workers when a real rate limit (`429`/`503`/CAPTCHA/`ErrorResponse` or 3× `/sgsync`) occurs. |
| `max_retries` | `2` | Retries per failed/blocked task (`0..5`). |

### Metro Groups (`[metro_groups]`) & Travel Patterns (`[[patterns]]`)
- `[metro_groups]`: Maps a metro label (e.g. `LON = ["LHR", "LGW", "LTN", "STN"]`) so multi-airport cities are queried in a single Google Flights request and can be paired across airports.
- `[[patterns]]`: One block per travel pattern:
  ```toml
  [[patterns]]
  name = "thu-eve-to-sat-night"
  outbound_day = "thu"                  # mon..sun
  outbound_after = "20:00"              # HH:MM (must be <= outbound_before)
  outbound_before = "23:59"             # HH:MM
  return_day = "sat"                    # mon..sun
  return_depart_after = "18:00"         # HH:MM local at destination
  return_arrive_before_next_day = "04:00" # HH:MM local at origin (next morning)
  ```

### Baggage Rules (`config/baggage_rules.toml`)
Maps 2-letter airline IATA codes (case-insensitive) to `personal_item_included`, `cabin_trolley_fee_usd`, and `note`, with a `[default]` fallback for unlisted carriers.

---

## Free Daily Cloud Deployment (GitHub Actions + Telegram)

### 1. Create a Telegram Bot
1. Message `@BotFather` on Telegram → `/newbot` → copy the **Bot Token**.
2. Send any message to your new bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` to copy your numeric **`chat.id`**.

### 2. Add GitHub Repository Secrets
In your GitHub repo: **Settings → Secrets and variables → Actions → New repository secret**:
- `TELEGRAM_BOT_TOKEN` — your BotFather token
- `TELEGRAM_CHAT_ID` — your numeric chat ID

### 3. Automatic & Manual Runs
The workflow in `.github/workflows/daily_flights.yml`:
- Runs automatically every day at **`03:17 UTC`** (`05:17 IST` / `06:17 IDT`, cron `17 3 * * *`) using **`--fetcher kiwi`** (Google Flights blocks GitHub Actions' Azure datacenter IPs, whereas Kiwi runs the full 5-month European scan in explicit 5-airport batches with narrowed hour windows and auto-split on Kiwi's 50-result cap in ~15–25 minutes, and still attaches direct Google Flights booking links).
- Can be triggered manually anytime under **Actions → Daily Flight Discovery → Run workflow** (enter a positive integer in `max_weekends` for a quick test, or leave blank for the full 5-month run).
- Commits `data/` back to the repo on uncapped runs (Option B) and uploads `reports/*.md` as a 14-day workflow artifact.

To test Telegram locally:
```bash
export TELEGRAM_BOT_TOKEN="123456:ABC..."
export TELEGRAM_CHAT_ID="987654321"
.venv/bin/flight-engine run --config config/tlv_europe.toml --max-weekends 1 --max-tasks 50
```
