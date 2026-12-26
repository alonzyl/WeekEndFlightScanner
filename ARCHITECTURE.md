# Architecture & AI Agent Guide

This document explains how `WeekEndFlightScanner` is structured, why key design decisions were made, and every non-obvious invariant an AI agent or contributor must preserve when modifying this repository.

---

## 1. Design Philosophy

- **Config-driven, never hardcoded:** Origin, regions, currency, budgets, baggage mode, weekend patterns, metro groups, and rate limits all live in `config/*.toml`. Python code stays generic for any origin/profile.
- **Stateless-first (Option B / Option A):** Default Option B stores lightweight atomic JSON files (`data/routes_cache.json` + `data/history/YYYY-MM-DD.json`) committed in Git—no database server required. Setting `save_history = false` switches to pure stateless Option A (`NullRunStore`) with zero code changes.
- **Replaceable seams:** Every external boundary is a 1-method `typing.Protocol` in `src/flight_engine/models.py` (`RouteSource`, `QuoteFetcher`, `RunStore`, `Notifier`).
- **Honest coverage:** Unpriced or unverified flights are never recommended. Every planned `SearchTask` produces a 1:1 `TaskAudit` (`ok`, `empty`, `truncated`, `blocked`, `error`) reported in the Search Coverage Report.
- **Ponytail discipline:** Follow `.agents/rules/ponytail.md`—smallest complete solution, stdlib before new dependencies, explicit `# shortcut:` comments on intentional limits, and focused tests on risky logic.

---

## 2. Pipeline & Data Flow

```text
config/*.toml
      │
      ▼  config.py (tomllib + Pydantic extra="forbid")
ProfileConfig + BaggageRulesConfig
      │
      ▼  Phase 1: sources/__init__.py (concurrent asyncio.gather)
┌──────────────────────────────────────────────────────────┐
│ KiwiGraphqlSource  │ IaaGovSource │ WizzMap │ Ryanair    │
└──────────────────────────────────────────────────────────┘
      │  filtered offline by sources/geo.py (airportsdata)
      ▼  DiscoveryResult (eligible hints + IAA-only charters)
      │
      ▼  Phase 1.5: calendar_tasks.py (pure, deterministic)
SearchTask[]  +  PatternWindow[]
  (metro-collapsed, merged hour spans, post-midnight spillover,
   pruned against non-expired dead_weekday_dates from RunStore)
      │
      ▼  Phase 2: queue_runner.py (asyncio.Queue + RateGate)
      │           ──► fetchers/google_ssr.py (curl_cffi Chrome TLS)
Quote[]  +  TaskAudit[]  (strict 1:1 parity with SearchTask[])
      │
      ▼  Phase 3: trips.py (pure combiner + ZoneInfo DST + ranking)
TripDeal[]  ──► DailyRunReport
      │
      ├──► storage.py  (JsonRunStore atomic writes OR NullRunStore)
      └──► notify.py   (FileAndConsoleNotifier + TelegramNotifier)
```

---

## 3. Repository Map

| Path | Responsibility |
|---|---|
| `config/tlv_europe.toml` | Active TLV → Europe travel profile (all user-tunable controls). |
| `config/baggage_rules.toml` | Per-carrier personal-item & cabin-trolley fee table. |
| `src/flight_engine/models.py` | Frozen domain dataclasses (`RouteHint`, `SearchTask`, `FlightLeg`, `Quote`, `TaskAudit`, `TripDeal`, `DailyRunReport`) + the 4 `Protocol` interfaces. |
| `src/flight_engine/config.py` | `tomllib` loader + Pydantic validation (`extra="forbid"`, clock order, IATA/ISO-3 validation, case normalization). |
| `src/flight_engine/sources/geo.py` | Offline `airportsdata` lookup for country, city, IANA timezone, and region/country eligibility. |
| `src/flight_engine/sources/iaa_gov.py` | Paginated `data.gov.il` CKAN API (Ben Gurion live ~4-day schedule; returns `[]` for non-TLV origins). |
| `src/flight_engine/sources/airline_maps.py` | Wizz Air `asset/map` (scrapes live API version with redirect following; avoids Kasada-blocked POST search) + Ryanair `farfnd/v4/oneWayFares` (paginated auto-resume check). |
| `src/flight_engine/sources/kiwi_graphql.py` | Keyless Kiwi `umbrella/v2/graphql` (`limit=50` w/ batch auto-split, sample windows, enforces `max_stops` on `sectorSegments`). |
| `src/flight_engine/sources/__init__.py` | Concurrent Phase-1 orchestrator (`discover_all_routes`), fault isolation (propagates `CancelledError`), IAA-only charter detection. |
| `src/flight_engine/calendar_tasks.py` | Pure task planner: generates `PatternWindow`s, collapses metro groups, handles pre-/post-midnight outbound spillover and next-day post-midnight returns, merges adjacent/overlapping hour spans, and prunes dead weekdays. |
| `src/flight_engine/queue_runner.py` | Stdlib `asyncio.Queue` + `RateGate` (serialized pacing, jitter, shared global cooldown circuit breaker, retries, optional `split_on_truncated` dynamic task splitting, guaranteed `TaskAudit`). |
| `src/flight_engine/fetchers/google_ssr.py` | Google Flights public SSR fetcher: custom `tfs` encoder (fields 8–9 server-side departure hours + multi-airport), `raw_decode` `ds:1` parser, `price_token` currency verification, deterministic `/booking?tfs=` builder, ref-counted session resets, local `/sgsync` retry. Works on residential IPs (throttled on cloud/Azure IPs). |
| `src/flight_engine/fetchers/kiwi_graphql.py` | Kiwi.com keyless GraphQL `QuoteFetcher` + `build_kiwi_batch_tasks` / `split_kiwi_task` (5-airport batches narrowed to exact departure hour windows, detects Kiwi's 50-result server cap at `>= 45` and auto-splits down to single airports / hour slices, generates direct Google Flights `/booking?tfs=` links, works on GitHub Actions Azure runners). |
| `src/flight_engine/fetchers/skyscanner.py` | Skyscanner `QuoteFetcher` backed by `$0` free-tier `SERPAPI_API_KEY` (`skyscanner_flights`, persistent `skyscanner_geo_ids.json` cache), `build_skyscanner_top_deal_tasks` (`--skyscanner-top N`), and deterministic `build_skyscanner_url`. |
| `src/flight_engine/trips.py` | Pure Phase-3 combiner: pairs outbound × return across mixed airlines & metro airports, DST-safe `ZoneInfo` usable hours, baggage adjustment, deduplication, weighted scoring, and per-metro `max_deals_per_destination` capping. |
| `src/flight_engine/storage.py` | `JsonRunStore` (Option B atomic `.tmp` + `os.replace`, per-`(airport, weekday)` cached-on dates, origin-scoped) and `NullRunStore` (Option A). |
| `src/flight_engine/notify.py` | Markdown report renderer, Telegram HTML chunker (`<= 4000` chars with safe tag-preserving splitting & escaping), `FileAndConsoleNotifier`, `TelegramNotifier`. |
| `src/flight_engine/cli.py` | `argparse` CLI (`flight-engine run`), wires Phases 1–3, updates dead-weekday cache only on uncapped runs. |
| `.github/workflows/daily_flights.yml` | Free daily GitHub Actions cron (`03:17 UTC` / `05:17 IST`, 330m timeout, safe env-var input validation, commits `data/` on uncapped runs with earlier-day history protection). |
| `tests/` | 29 fast offline unit tests (`httpx.MockTransport` and injected `fetch_html`/`sleep`/`clock`—zero live network calls). |
| `RESEARCH_REPORT.md` | Full empirical feasibility investigation and live endpoint probe evidence (2026-12-04). |

---

## 4. Critical Invariants & Empirical Gotchas (Do Not Break)

These details were empirically verified against live endpoints and code reviews. Changing them without re-verifying live will silently break results:

1. **Google Flights SSR vs RPC (August 2026 Protocol Shift):**
   - Unsigned `FlightsFrontendService` POST RPCs (`GetShoppingResults`, `GetExploreDestinations`, `GetCalendarGraph`, `GetBookingResults`) fail with gRPC Error `[13]` (`x-goog-batchexecute-bgr` BotGuard).
   - **Always use public SSR `GET https://www.google.com/travel/flights?tfs=...&hl=en&gl=IL&curr=USD`** with Chrome TLS impersonation (`curl_cffi` `AsyncSession(impersonate="chrome", discard_cookies=True)`) and the `SOCS` consent cookie.
2. **Real `ds:1` Row Layout & Midnight Encoding (`google_ssr.py`):**
   - Flight legs live at **`row[0][2]`** (`row[0][0]` is the airline code string, `row[0][1]` is airline names).
   - Google encodes `00:xx` midnight times as **`[None, mm]`** (e.g. `00:55` arrives as `[None, 55]`). `_parse_local_dt` treats a `None` hour as `0` while rejecting all-`None` arrays.
   - Always extract `ds:1` with `json.JSONDecoder().raw_decode`—never a non-greedy regex ending in `});`.
3. **Currency Verification (`google_ssr.py`):**
   - Google can silently ignore `&curr=` and return local currency integers (e.g., `ILS` instead of `USD`). Every quote MUST verify `fli.core.extract_currency_from_price_token(row[1][1]) == task.currency`; missing or mismatched tokens are dropped.
4. **`/sgsync` vs Hard Rate Limits (`google_ssr.py` + `queue_runner.py`):**
   - ~4–5% of Google SSR GETs redirect to `/sgsync` ("Verifying..." cookie check). This is **not** a rate-limit ban and clears immediately on fresh session + `0.5s`/`1.5s` retry.
   - `GoogleSsrFetcher.fetch()` retries `/sgsync` up to 2 times locally (3 attempts total) and **only** returns `status="blocked"` (triggering `RateGate`'s 180s global cooldown) if all 3 attempts hit `/sgsync`—or immediately on `HTTP 429`/`503`, `/sorry/`, CAPTCHA, or `ds:1` gRPC `ErrorResponse` codes `(8, 13, 14)`.
   - Never call `session.close()` on a shared `AsyncSession` while sibling workers are in flight; `_TrackedSession` ref-counts active requests and closes retired sessions only when `in_flight == 0`.
5. **Post-Midnight Outbound & Return Windows (`calendar_tasks.py` + `trips.py`):**
   - Outbound evening patterns ending at `23:59` with `tolerance_minutes = 120` spill into `00:00–01:59` the next morning (e.g. before Ben Gurion's `01:40` curfew).
   - Return patterns with `return_arrive_before_next_day = "04:00"` require querying both `return_day` evening AND `return_day + 1` post-midnight (`00:00..06:00` with tolerance).
   - `cli.py` starts searching from `date.today() + timedelta(days=1)` so already-departed flights today do not trigger invalid-date `ds:1` errors.
6. **Dead-Weekday Cache Safety (`storage.py` + `cli.py`):**
   - `routes_cache.json` stores a cached-on ISO date **per `(airport, weekday)`** and checks `origin` on load so entries truly expire after `negative_cache_days` instead of resetting daily.
   - `_derive_dead_weekday_dates` verifies per-airport quotes across both Google and batched/split Kiwi tasks and only marks a weekday dead when **all** verified tasks on that weekday had zero quotes for that airport (never when any task on that weekday was `truncated`, `blocked`, or `error`).
   - Capped runs (`--max-weekends` or `--max-tasks`) **never** overwrite `data/` cache or history.
7. **Deterministic Booking Deep Links (`google_ssr.py`):**
   - Built offline via `fli.search._proto.build_tfs_token` (`https://www.google.com/travel/flights/booking?tfs=...&hl=en&gl=IL&curr=USD`). These do not expire and require no session ID.

---

## 5. Intentional Shortcuts (Marked `# shortcut:` in Code)

1. **`calendar_tasks.py`:** v1 emits one-way tasks only; packaged `legacy_rt_hubs` round-trip tasks are deferred until a two-step round-trip fetcher returns both legs and a verified round-trip booking URL.
2. **`queue_runner.py`:** In-memory `asyncio.Queue` sized for one daily batch process (~1k–10k requests/day); upgrade to SQLite/Redis only if multiple processes share a queue.
3. **`storage.py`:** Flat JSON files committed to Git (Option B); upgrade to SQLite/Postgres only for multi-user or multi-year SQL analytics.
4. **`config/baggage_rules.toml`:** Manually maintained carrier trolley fees in USD; non-USD `cabin_bag` profiles intentionally do not add raw USD fees to non-USD totals.

---

## 6. How to Extend Safely

- **Add a new Phase-1 route source:** Implement `RouteSource` (`name: str` + `async def discover(self, origin: str, horizon_days: int) -> list[RouteHint]`) and append it in `sources/__init__.py:default_route_sources`.
- **Add/swap a Phase-2 quote fetcher:** Implement `QuoteFetcher` (`name: str` + `async def fetch(self, task: SearchTask) -> tuple[list[Quote], TaskAudit]`) and wire it in `cli.py`.
- **Add a new notification channel:** Implement `Notifier` (`async def send(self, report: DailyRunReport) -> None`) and append it in `cli.py`.
- **Always run before committing:**
  ```bash
  .venv/bin/ruff check src tests
  .venv/bin/pytest -v
  ```
