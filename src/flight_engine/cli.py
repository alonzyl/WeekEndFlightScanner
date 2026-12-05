"""CLI entry point wiring Phase 1 -> Phase 1.5 -> Phase 2 -> Phase 3."""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import date, timedelta
from pathlib import Path

from flight_engine.calendar_tasks import build_search_tasks
from flight_engine.config import load_baggage_rules, load_profile
from flight_engine.fetchers import GoogleSsrFetcher
from flight_engine.models import DailyRunReport, Notifier, SearchTask, TaskAudit
from flight_engine.notify import FileAndConsoleNotifier, TelegramNotifier
from flight_engine.queue_runner import run_search_queue
from flight_engine.sources import discover_all_routes
from flight_engine.storage import build_run_store
from flight_engine.trips import build_trip_deals

logger = logging.getLogger(__name__)


def _derive_dead_weekday_dates(
    tasks: list[SearchTask],
    audits: list[TaskAudit],
    existing: dict[str, dict[int, date]],
    run_date: date,
) -> dict[str, dict[int, date]]:
    """Update per-(airport, weekday) dead dates only when ALL tasks for that weekday were empty."""
    task_by_id = {t.task_id: t for t in tasks}
    statuses_by_key: dict[tuple[str, int], set[str]] = {}

    for audit in audits:
        task = task_by_id.get(audit.task_id)
        if task is None or task.direction == "round_trip":
            continue
        airports = task.destinations if task.direction == "outbound" else task.origins
        wd = task.departure_date.weekday()
        for code in airports:
            if len(airports) == 1 or audit.status == "ok":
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


async def run_engine(
    config_path: Path,
    baggage_path: Path,
    *,
    dry_run: bool = False,
    max_weekends: int | None = None,
    max_tasks: int | None = None,
    send_telegram: bool = True,
) -> DailyRunReport:
    """Execute one full daily flight discovery run."""
    if max_weekends is not None and max_weekends < 1:
        raise ValueError("max_weekends must be >= 1")
    if max_tasks is not None and max_tasks < 1:
        raise ValueError("max_tasks must be >= 1")

    profile = load_profile(config_path)
    baggage_rules = load_baggage_rules(baggage_path)
    store = build_run_store(profile)
    today = date.today()
    is_capped = max_weekends is not None or max_tasks is not None

    # Phase 1: Route discovery
    discovery = await discover_all_routes(profile)
    logger.info(
        "Phase 1 complete: %d eligible airports (%s)",
        len(discovery.airports),
        discovery.source_counts,
    )

    # Phase 1.5: Task planning
    dead_dates = store.load_dead_weekday_dates(profile.origin, profile.negative_cache_days)
    dead_weekdays = {k: set(v.keys()) for k, v in dead_dates.items()}
    # Start tomorrow so already-departed flights today don't trigger invalid-date errors.
    tasks, windows = build_search_tasks(
        profile,
        list(discovery.hints),
        start_date=today + timedelta(days=1),
        dead_weekdays=dead_weekdays,
        max_weekends=max_weekends,
    )
    if max_tasks is not None:
        tasks = tasks[:max_tasks]
    logger.info("Phase 1.5 planned %d SearchTasks across %d windows", len(tasks), len(windows))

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

    # Phase 2: Smart async queue + Google Flights SSR
    fetcher = GoogleSsrFetcher()
    try:
        quotes, audits = await run_search_queue(tasks, fetcher, profile.rate_limit)
    finally:
        await fetcher.aclose()

    # Phase 3: Trip combination, storage, and notifications
    deals = build_trip_deals(profile, baggage_rules, windows, quotes)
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
    )

    if not is_capped:
        updated_dead = _derive_dead_weekday_dates(tasks, audits, dead_dates, today)
        store.save_run(report, updated_dead)
    else:
        logger.info("Skipping history/cache persistence for capped test run")

    notifiers: list[Notifier] = [FileAndConsoleNotifier(profile.report_dir)]
    if send_telegram:
        notifiers.append(TelegramNotifier())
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
    run_cmd.add_argument("--dry-run", action="store_true", help="Run Phase 1 + planning only")
    run_cmd.add_argument(
        "--max-weekends", type=_positive_int, default=None, help="Limit rolling weekends (>= 1)"
    )
    run_cmd.add_argument(
        "--max-tasks", type=_positive_int, default=None, help="Cap Phase-2 HTTP tasks (>= 1)"
    )
    run_cmd.add_argument("--no-telegram", action="store_true", help="Skip Telegram delivery")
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
            max_weekends=args.max_weekends,
            max_tasks=args.max_tasks,
            send_telegram=not args.no_telegram,
        )
    )
    print(
        f"Done: {len(report.discovered_airports)} airports, "
        f"{len(report.audits)} tasks executed, {len(report.deals)} deals found."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
