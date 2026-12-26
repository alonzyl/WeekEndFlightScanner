"""CLI entry point wiring Phase 1 -> Phase 1.5 -> Phase 2 -> Phase 3."""

from __future__ import annotations

import argparse
import asyncio
import logging
from dataclasses import replace
from datetime import date, timedelta
from itertools import zip_longest
from pathlib import Path
from typing import Literal

from flight_engine.calendar_tasks import build_coverage_summary, build_search_tasks
from flight_engine.config import load_baggage_rules, load_profile
from flight_engine.fetchers import (
    GoogleSsrFetcher,
    KiwiQuoteFetcher,
    SkyscannerQuoteFetcher,
    build_kiwi_batch_tasks,
    build_kiwi_direct_rt_tasks,
    build_kiwi_round_trip_tasks,
    build_skyscanner_tasks,
    build_skyscanner_top_deal_tasks,
    fetch_direct_airline_quotes,
    split_kiwi_task,
)
from flight_engine.fetchers.kiwi_graphql import weekday_hub_checks
from flight_engine.intelligence import Discovery
from flight_engine.models import DailyRunReport, Notifier, Quote, SearchTask, TaskAudit
from flight_engine.notify import FileAndConsoleNotifier, TelegramNotifier
from flight_engine.queue_runner import run_search_queue
from flight_engine.sources import discover_all_routes
from flight_engine.storage import build_run_store
from flight_engine.trips import build_trip_report_deals

logger = logging.getLogger(__name__)
FetcherMode = Literal["google", "kiwi", "skyscanner", "both", "all"]


def _derive_dead_weekday_dates(
    tasks: list[SearchTask],
    audits: list[TaskAudit],
    existing: dict[str, dict[int, date]],
    run_date: date,
    *,
    quotes: list[Quote] | None = None,
) -> dict[str, dict[int, date]]:
    """Update per-(airport, weekday) dead dates only when all verified tasks were empty."""
    task_by_id = {t.task_id: t for t in tasks}
    quoted_keys: set[tuple[str, str, date]] | None = None
    if quotes is not None:
        quoted_keys = set()
        for q in quotes:
            if not q.legs or q.direction == "round_trip":
                continue
            remote = q.legs[-1].destination if q.direction == "outbound" else q.legs[0].origin
            quoted_keys.add((q.direction, remote.strip().upper(), q.legs[0].departure_local.date()))

    statuses_by_key: dict[tuple[str, int], set[str]] = {}

    for audit in audits:
        if audit.direction == "round_trip" or audit.target == "REGION":
            continue
        task = task_by_id.get(audit.task_id)
        if task is not None:
            if task.metro_code == "REGION":
                continue
            airports = task.destinations if task.direction == "outbound" else task.origins
            dep_day = task.departure_date
        else:
            # Dynamically split Kiwi subtask: audit.target holds comma-separated IATA airport codes.
            try:
                dep_day = date.fromisoformat(audit.departure_date)
            except ValueError:
                continue
            airports = tuple(
                c.strip().upper()
                for c in audit.target.split(",")
                if len(c.strip()) == 3 and c.strip().isalpha()
            )
            if not airports:
                continue

        wd = dep_day.weekday()
        for code in airports:
            if audit.status in ("ok", "empty"):
                if quoted_keys is not None:
                    per_status = (
                        "ok" if (audit.direction, code, dep_day) in quoted_keys else "empty"
                    )
                    statuses_by_key.setdefault((code, wd), set()).add(per_status)
                elif len(airports) == 1 or audit.status == "ok":
                    statuses_by_key.setdefault((code, wd), set()).add(audit.status)
            else:
                statuses_by_key.setdefault((code, wd), set()).add(audit.status)

    merged: dict[str, dict[int, date]] = {k: dict(v) for k, v in existing.items()}
    for (code, wd), statuses in statuses_by_key.items():
        if "ok" in statuses:
            if code in merged:
                merged[code].pop(wd, None)
        elif statuses == {"empty"}:
            # Keep original cached-on date if already present so expiry clock never resets forever.
            merged.setdefault(code, {}).setdefault(wd, run_date)
    return {k: v for k, v in merged.items() if v}


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return parsed


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


async def run_engine(
    config_path: Path,
    baggage_path: Path,
    *,
    dry_run: bool = False,
    fetcher_mode: FetcherMode | None = None,
    skyscanner_top_deals: int | None = None,
    max_weekends: int | None = None,
    max_tasks: int | None = None,
    send_telegram: bool = True,
    delta_only: bool = False,
) -> DailyRunReport:
    """Execute one full daily flight discovery run."""
    if max_weekends is not None and max_weekends < 1:
        raise ValueError("max_weekends must be >= 1")
    if max_tasks is not None and max_tasks < 1:
        raise ValueError("max_tasks must be >= 1")
    if skyscanner_top_deals is not None and skyscanner_top_deals < 0:
        raise ValueError("skyscanner_top_deals must be >= 0")

    profile = load_profile(config_path)
    baggage_rules = load_baggage_rules(baggage_path)
    active_mode: FetcherMode = fetcher_mode or profile.fetcher
    store = build_run_store(profile)
    today = date.today()
    start_date = today + timedelta(days=1)
    is_capped = max_weekends is not None or max_tasks is not None

    # Phase 1: Route discovery (live sources + seed_airports + cached live discoveries)
    cached_airport_dates = (
        store.load_discovered_airport_dates(profile.origin, profile.discovery_cache_days)
        if profile.discovery_cache_days > 0
        else {}
    )
    discovery = await discover_all_routes(
        profile, cached_airports=list(cached_airport_dates.keys())
    )
    logger.info(
        "Phase 1 complete: %d eligible airports (%s)",
        len(discovery.airports),
        discovery.source_counts,
    )

    # Phase 1.5: Task planning
    dead_dates = (
        store.load_dead_weekday_dates(profile.origin, profile.negative_cache_days)
        if profile.negative_cache_days > 0
        else {}
    )
    dead_weekdays = {k: set(v.keys()) for k, v in dead_dates.items()}
    google_tasks, windows = build_search_tasks(
        profile,
        list(discovery.hints),
        start_date=start_date,
        dead_weekdays=dead_weekdays,
        max_weekends=max_weekends,
    )
    if dead_weekdays:
        expected_tasks, _ = build_search_tasks(
            profile,
            list(discovery.hints),
            start_date=start_date,
            dead_weekdays=None,
            max_weekends=max_weekends,
        )
    else:
        expected_tasks = list(google_tasks)
    use_google = active_mode in ("google", "both", "all")
    use_kiwi = active_mode in ("kiwi", "both", "all")
    use_skyscanner = active_mode in ("skyscanner", "all")

    kiwi_tasks = build_kiwi_batch_tasks(profile, google_tasks) if use_kiwi else []
    direct_rt_seed = build_kiwi_direct_rt_tasks(profile, start_date, max_weekends=max_weekends)
    direct_rt_tasks = direct_rt_seed if use_kiwi else []
    if use_skyscanner:
        skyscanner_tasks = build_skyscanner_tasks(
            profile, google_tasks if google_tasks else direct_rt_seed
        )
    else:
        skyscanner_tasks = []
    if not use_google:
        google_tasks = []

    if max_tasks is not None:
        kiwi_bucket = kiwi_tasks if kiwi_tasks else direct_rt_tasks
        buckets = [b for b in (kiwi_bucket, google_tasks, skyscanner_tasks) if b]
        if len(buckets) == 1:
            del buckets[0][max_tasks:]
        elif len(buckets) > 1:
            rem = max_tasks
            for idx, b in enumerate(buckets):
                slots_left = len(buckets) - idx
                share = max(1, rem // slots_left) if rem >= slots_left else rem
                del b[share:]
                rem = max(0, rem - len(b))

    logger.info(
        "Phase 1.5 planned %d kiwi + %d direct-rt + %d google + %d skyscanner tasks "
        "across %d windows (fetcher=%s)",
        len(kiwi_tasks),
        len(direct_rt_tasks),
        len(google_tasks),
        len(skyscanner_tasks),
        len(windows),
        active_mode,
    )

    if dry_run:
        return DailyRunReport(
            run_date=today,
            profile_name=profile.name,
            origin=profile.origin,
            currency=profile.currency,
            discovered_airports=discovery.airports,
            iaa_physical_only_airports=discovery.iaa_physical_only_airports,
            deals=(),
            audits=(),
            source_counts=discovery.source_counts,
        )

    # Phase 2: Smart async queue with selected fetcher(s)
    quotes: list[Quote] = []
    audits: list[TaskAudit] = []
    stats: dict[str, int] = {}

    if kiwi_tasks or direct_rt_tasks:
        kiwi_fetcher = KiwiQuoteFetcher(profile)
        kiwi_rl = profile.rate_limit.model_copy(
            update={"min_interval_seconds": min(profile.rate_limit.min_interval_seconds, 0.5)}
        )
        try:
            k_quotes: list[Quote] = []
            k_audits: list[TaskAudit] = []
            if kiwi_tasks:
                k_quotes, k_audits = await run_search_queue(
                    kiwi_tasks,
                    kiwi_fetcher,
                    kiwi_rl,
                    stats=stats,
                    split_on_truncated=split_kiwi_task,
                )
                quotes.extend(k_quotes)
                audits.extend(k_audits)

            # Stage 2: Schedule-pruned + direct Kiwi round-trip passes.
            kiwi_rt_tasks: list[SearchTask] = []
            if k_quotes:
                kiwi_rt_tasks.extend(build_kiwi_round_trip_tasks(profile, windows, k_quotes))
                if profile.all_week:
                    kiwi_rt_tasks.extend(weekday_hub_checks(profile, k_quotes, kiwi_rt_tasks))
            if direct_rt_tasks:
                already_rt = {
                    (c.strip().upper(), t.departure_date, t.return_date)
                    for t in kiwi_rt_tasks
                    for c in t.destinations
                    if t.direction == "round_trip"
                }
                kiwi_rt_tasks.extend(
                    t
                    for t in direct_rt_tasks
                    if any(
                        (c.strip().upper(), t.departure_date, t.return_date) not in already_rt
                        for c in t.destinations
                    )
                )
            if max_tasks is not None:
                remaining = max(
                    0, max_tasks - len(k_audits) - len(google_tasks) - len(skyscanner_tasks)
                )
                kiwi_rt_tasks = kiwi_rt_tasks[:remaining]
            if kiwi_rt_tasks:
                logger.info(
                    "Stage 2 planned %d Kiwi round-trip tasks across %d windows",
                    len(kiwi_rt_tasks),
                    len(windows),
                )
                rt_quotes, rt_audits = await run_search_queue(
                    kiwi_rt_tasks,
                    kiwi_fetcher,
                    kiwi_rl,
                    stats=stats,
                    split_on_truncated=split_kiwi_task,
                )
                quotes.extend(rt_quotes)
                audits.extend(rt_audits)
        finally:
            await kiwi_fetcher.aclose()

    if profile.direct_airlines and max_tasks is None:
        horizon_end = start_date + timedelta(days=profile.horizon_months * 30 + 3)
        if max_weekends is not None:
            horizon_end = min(
                horizon_end, start_date + timedelta(days=max_weekends * 7 + profile.max_nights)
            )
        direct_quotes, direct_audits = await fetch_direct_airline_quotes(
            profile, discovery.airports, start_date, horizon_end
        )
        quotes.extend(direct_quotes)
        audits.extend(direct_audits)

    if google_tasks:
        google_fetcher = GoogleSsrFetcher()
        try:
            g_quotes, g_audits = await run_search_queue(
                google_tasks, google_fetcher, profile.rate_limit, stats=stats
            )
            quotes.extend(g_quotes)
            audits.extend(g_audits)
        finally:
            await google_fetcher.aclose()

    if skyscanner_tasks:
        sky_fetcher = SkyscannerQuoteFetcher(profile)
        if not sky_fetcher.configured:
            logger.warning("Skipping Skyscanner Phase 2: SERPAPI_API_KEY is not set")
        else:
            try:
                s_quotes, s_audits = await run_search_queue(
                    skyscanner_tasks, sky_fetcher, profile.rate_limit, stats=stats
                )
                quotes.extend(s_quotes)
                audits.extend(s_audits)
            finally:
                await sky_fetcher.aclose()

    # Phase 3: Trip combination, optional $0 free-tier Skyscanner top-deal re-pricing, and reports
    phase2_audits = list(audits)
    scan = Discovery(profile, today) if profile.all_week else None
    deals, cheap_deals, all_offers = build_trip_report_deals(
        profile, baggage_rules, windows, quotes, discovery=scan
    )

    verify_limit = (
        skyscanner_top_deals if skyscanner_top_deals is not None else profile.skyscanner_top_deals
    )
    if verify_limit > 0 and not use_skyscanner and (deals or cheap_deals):
        budget = verify_limit
        if max_tasks is not None:
            budget = min(budget, max(0, max_tasks - len(audits)))
        if budget > 0:
            ranked_candidates = [
                d for pair in zip_longest(deals, cheap_deals) for d in pair if d is not None
            ]
            verify_tasks = build_skyscanner_top_deal_tasks(profile, ranked_candidates, budget)
            if verify_tasks:
                sky_verifier = SkyscannerQuoteFetcher(profile)
                if not sky_verifier.configured:
                    logger.warning(
                        "Skipping Stage 3 Skyscanner verification: SERPAPI_API_KEY is not set"
                    )
                else:
                    logger.info(
                        "Stage 3 verifying top %d deal task(s) on Skyscanner", len(verify_tasks)
                    )
                    try:
                        v_quotes, v_audits = await run_search_queue(
                            verify_tasks, sky_verifier, profile.rate_limit, stats=stats
                        )
                        audits.extend(v_audits)
                        if v_quotes:
                            quotes.extend(v_quotes)
                            scan = Discovery(profile, today) if profile.all_week else None
                            deals, cheap_deals, all_offers = build_trip_report_deals(
                                profile, baggage_rules, windows, quotes, discovery=scan
                            )
                    finally:
                        await sky_verifier.aclose()

    planned_tasks = [*kiwi_tasks, *google_tasks, *skyscanner_tasks]
    coverage = build_coverage_summary(
        expected_tasks, phase2_audits, planned_tasks=planned_tasks, quotes=quotes
    )
    report = DailyRunReport(
        run_date=today,
        profile_name=profile.name,
        origin=profile.origin,
        currency=profile.currency,
        discovered_airports=discovery.airports,
        iaa_physical_only_airports=discovery.iaa_physical_only_airports,
        deals=tuple(deals),
        audits=tuple(audits),
        source_counts=discovery.source_counts,
        coverage=replace(coverage, search_stats=stats),
        cheap_deals=tuple(cheap_deals),
    )

    if not is_capped:
        if profile.negative_cache_days > 0:
            updated_dead = (
                _derive_dead_weekday_dates(
                    planned_tasks, phase2_audits, dead_dates, today, quotes=quotes
                )
                if planned_tasks
                else dead_dates
            )
        else:
            updated_dead = {}
        updated_discovered_dates = dict(cached_airport_dates)
        for code in discovery.live_airports:
            updated_discovered_dates[code] = today
        store.save_run(
            report,
            updated_dead,
            full_offers=all_offers,
            comparison_scope=scan.scope if scan else None,
            daily_minima=scan.prices if scan else None,
            discovered_airport_dates=updated_discovered_dates,
        )
    else:
        logger.info("Skipping history/cache persistence for capped test run")

    notifiers: list[Notifier] = [FileAndConsoleNotifier(profile.report_dir)]
    if send_telegram:
        notifiers.append(TelegramNotifier(delta_only=delta_only))
    for notifier in notifiers:
        await notifier.send(report)

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="flight-engine", description="Flight Discovery Engine")
    sub = parser.add_subparsers(dest="command", required=True)
    run_cmd = sub.add_parser("run", help="Execute a daily discovery run")
    run_cmd.add_argument("--config", type=Path, required=True, help="Path to profile TOML")
    run_cmd.add_argument(
        "--baggage-rules",
        type=Path,
        default=Path("config/baggage_rules.toml"),
        help="Path to baggage rules TOML",
    )
    run_cmd.add_argument(
        "--fetcher",
        choices=("google", "kiwi", "skyscanner", "both", "all"),
        default=None,
        help="Override Phase-2 pricing fetcher (google, kiwi, skyscanner, both, or all)",
    )
    run_cmd.add_argument(
        "--skyscanner-top",
        type=_non_negative_int,
        default=None,
        help="Re-price top N finalist deals on Skyscanner ($0 SerpApi free-tier budget safe)",
    )
    run_cmd.add_argument("--dry-run", action="store_true", help="Run Phase 1 + planning only")
    run_cmd.add_argument(
        "--max-weekends", type=_positive_int, default=None, help="Limit rolling weekends (>= 1)"
    )
    run_cmd.add_argument(
        "--max-tasks", type=_positive_int, default=None, help="Cap Phase-2 HTTP tasks (>= 1)"
    )
    run_cmd.add_argument("--no-telegram", action="store_true", help="Skip Telegram delivery")
    run_cmd.add_argument(
        "--delta-only",
        action="store_true",
        help="Telegram: only send newly dropped cheap deals (skip repeat alerts)",
    )
    run_cmd.add_argument("-v", "--verbose", action="store_true", help="Enable DEBUG logging")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    report = asyncio.run(
        run_engine(
            args.config,
            args.baggage_rules,
            dry_run=args.dry_run,
            fetcher_mode=args.fetcher,
            skyscanner_top_deals=args.skyscanner_top,
            max_weekends=args.max_weekends,
            max_tasks=args.max_tasks,
            send_telegram=not args.no_telegram,
            delta_only=args.delta_only,
        )
    )
    print(
        f"Done: {len(report.discovered_airports)} airports, "
        f"{len(report.audits)} tasks executed, {len(report.deals)} deals + "
        f"{len(report.cheap_deals)} cheap deals found."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
