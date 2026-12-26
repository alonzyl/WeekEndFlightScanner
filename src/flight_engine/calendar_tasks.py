"""Pure Phase-1.5 planner: converts discovered routes + profile patterns into SearchTasks."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from flight_engine.config import ProfileConfig, TravelPattern, clock_to_minutes
from flight_engine.models import (
    CoverageSummary,
    Direction,
    Quote,
    RouteHint,
    SearchTask,
    TaskAudit,
)

_MINUTES_PER_DAY = 1440
_HOUR_SPAN_RE = re.compile(r":(\d{1,2})-(\d{1,2})(?::|\b|$)")


@dataclass(frozen=True)
class PatternWindow:
    """One concrete calendar occurrence of a configured travel pattern."""

    pattern: TravelPattern | None
    outbound_date: date
    return_date: date  # Nominal return evening date (e.g. Saturday or Sunday)
    unrestricted: bool = False


def weekend_key_for_return(return_date: date) -> tuple[int, int]:
    """Return the (iso_year, iso_week) weekend key, keeping Monday returns in the same weekend."""
    anchor = return_date - timedelta(days=1) if return_date.weekday() == 0 else return_date
    iso_year, iso_week, _ = anchor.isocalendar()
    return (iso_year, iso_week)


def generate_pattern_windows(
    profile: ProfileConfig,
    start_date: date,
    max_weekends: int | None = None,
) -> list[PatternWindow]:
    """Generate every concrete (outbound_date, return_date) window across the rolling horizon."""
    eff_start = max(start_date, profile.date_start) if profile.date_start else start_date
    end_date = (
        profile.date_end
        if profile.date_end is not None
        else start_date + timedelta(days=profile.horizon_months * 30 + 2)
    )
    windows: list[PatternWindow] = []
    seen_week_keys: set[tuple[int, int]] = set()

    cur = eff_start
    while cur <= end_date:
        wd = cur.weekday()
        for pat in profile.patterns:
            if wd != pat.outbound_weekday:
                continue
            delta = (pat.return_weekday - pat.outbound_weekday) % 7
            if delta == 0:
                delta = 7
            ret_date = cur + timedelta(days=delta)
            if ret_date > end_date:
                continue
            if any(b.overlaps(cur, ret_date) for b in profile.blackout_dates):
                continue
            week_key = weekend_key_for_return(ret_date)
            if (
                max_weekends is not None
                and week_key not in seen_week_keys
                and len(seen_week_keys) >= max_weekends
            ):
                continue
            seen_week_keys.add(week_key)
            windows.append(PatternWindow(pattern=pat, outbound_date=cur, return_date=ret_date))
        cur += timedelta(days=1)
    return windows


def _group_targets(
    airports: set[str],
    metro_groups: dict[str, list[str]],
    allow_same_city: bool,
) -> dict[str, tuple[str, ...]]:
    """Collapse multi-airport cities (e.g. LHR/LGW/LTN -> LON) into single query targets."""
    if not allow_same_city:
        return {code: (code,) for code in sorted(airports)}

    airport_to_metro: dict[str, str] = {}
    for metro, members in metro_groups.items():
        for code in members:
            airport_to_metro[code.upper()] = metro.upper()

    grouped: dict[str, list[str]] = {}
    for code in sorted(airports):
        key = airport_to_metro.get(code, code)
        grouped.setdefault(key, []).append(code)
    return {k: tuple(v) for k, v in sorted(grouped.items())}


def _merge_hour_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or adjacent integer hour spans [lo, hi] to avoid duplicate queries."""
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(spans):
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _outbound_day_spans(
    outbound_date: date,
    earliest_min: int,
    latest_min: int,
    tolerance_min: int,
    start_date: date,
) -> list[tuple[date, int, int]]:
    """Split an outbound window + tolerance across calendar day boundaries [0..23]."""
    lo_min = earliest_min - tolerance_min
    hi_min = latest_min + tolerance_min
    spans: list[tuple[date, int, int]] = []

    if lo_min < 0 and outbound_date > start_date:
        spans.append((outbound_date - timedelta(days=1), (_MINUTES_PER_DAY + lo_min) // 60, 23))

    spans.append((outbound_date, max(0, lo_min) // 60, min(23, hi_min // 60)))

    if hi_min >= _MINUTES_PER_DAY:
        overflow_h = min(23, (hi_min - _MINUTES_PER_DAY) // 60)
        spans.append((outbound_date + timedelta(days=1), 0, overflow_h))

    return spans


def build_search_tasks(
    profile: ProfileConfig,
    routes: list[RouteHint],
    start_date: date,
    dead_weekdays: dict[str, set[int]] | None = None,
    max_weekends: int | None = None,
) -> tuple[list[SearchTask], list[PatternWindow]]:
    """Build deduplicated outbound, return (incl. post-midnight), and legacy-RT SearchTasks."""
    dead = {k.strip().upper(): set(v) for k, v in (dead_weekdays or {}).items()}
    windows = generate_pattern_windows(profile, start_date, max_weekends=max_weekends)

    # Merge discovered airports and known operating weekdays across all Phase-1 sources.
    discovered: set[str] = set()
    known_days: dict[str, set[int]] = {}
    for hint in routes:
        code = hint.airport.strip().upper()
        if code == profile.origin:
            continue
        discovered.add(code)
        if hint.operating_weekdays:
            known_days.setdefault(code, set()).update(hint.operating_weekdays)

    targets = _group_targets(discovered, profile.metro_groups, profile.allow_same_city_airports)

    # Collect one-way hour spans per (direction, metro, dep_date) so overlapping patterns merge.
    # shortcut: v1 emits one-way legs only; packaged legacy_rt_hubs round-trip tasks are deferred
    # until a two-step RT fetcher returns both legs and a verified round-trip booking URL.
    ow_spans: dict[tuple[Direction, str, date], list[tuple[int, int]]] = {}

    def _is_pruned(codes: tuple[str, ...], weekday: int) -> bool:
        # Only skip if EVERY airport in the group is known dead on this weekday.
        return all(
            weekday in dead.get(c, set()) and weekday not in known_days.get(c, set()) for c in codes
        )

    for metro, codes in targets.items():
        if profile.rt_only:
            continue
        if profile.all_week:
            if max_weekends is not None and profile.patterns and not windows:
                continue
            eff_start = max(start_date, profile.date_start) if profile.date_start else start_date
            # Extend by +1 day past the horizon end so post-midnight returns on the final
            # weekend (return_date == horizon_end) are still queried.
            end = (
                profile.date_end
                if profile.date_end is not None
                else start_date + timedelta(days=profile.horizon_months * 30 + 3)
            )
            if max_weekends is not None and windows:
                cap_end = max(w.return_date for w in windows) + timedelta(days=1)
                end = min(end, cap_end) if profile.date_end is not None else cap_end
            elif max_weekends is not None:
                cap_end = eff_start + timedelta(days=max_weekends * 7 + profile.max_nights)
                end = min(end, cap_end) if profile.date_end is not None else cap_end
            last_out = (
                end - timedelta(days=profile.min_nights)
                if profile.date_end is not None
                else end - timedelta(days=1)
            )
            first_ret = (
                eff_start + timedelta(days=profile.min_nights)
                if profile.date_end is not None
                else eff_start + timedelta(days=1)
            )
            for offset in range((end - eff_start).days + 1):
                day = eff_start + timedelta(days=offset)
                if _is_pruned(codes, day.weekday()) or any(
                    b.overlaps(day, day) for b in profile.blackout_dates
                ):
                    continue
                if day <= last_out:
                    ow_spans["outbound", metro, day] = [(0, 23)]
                if day >= first_ret:
                    ow_spans["return", metro, day] = [(0, 23)]
            continue
        for win in windows:
            pat = win.pattern
            ret_wd = win.return_date.weekday()

            # 1. Outbound one-way spans (including post-midnight / pre-midnight tolerance spillover)
            for dep_day, lo_h, hi_h in _outbound_day_spans(
                win.outbound_date,
                clock_to_minutes(pat.outbound_after),
                clock_to_minutes(pat.outbound_before),
                profile.tolerance_minutes,
                start_date,
            ):
                if not _is_pruned(codes, dep_day.weekday()):
                    ow_spans.setdefault(("outbound", metro, dep_day), []).append((lo_h, hi_h))

            # 2A. Return evening one-way span (departs Europe on return_day evening)
            if not _is_pruned(codes, ret_wd):
                ret_lo = max(
                    0,
                    (clock_to_minutes(pat.return_depart_after) - profile.tolerance_minutes) // 60,
                )
                ow_spans.setdefault(("return", metro, win.return_date), []).append((ret_lo, 23))

            # 2B. Post-midnight return span (e.g. A3 928 dep 00:55 Mon -> arr TLV 02:55 Mon)
            arr_limit_min = (
                clock_to_minutes(pat.return_arrive_before_next_day) + profile.tolerance_minutes
            )
            next_day = win.return_date + timedelta(days=1)
            if arr_limit_min > 0 and not _is_pruned(codes, next_day.weekday()):
                latest_post_midnight_h = min(23, arr_limit_min // 60)
                ow_spans.setdefault(("return", metro, next_day), []).append(
                    (0, latest_post_midnight_h)
                )

    tasks: list[SearchTask] = []
    for (direction, metro, dep_day), raw_spans in ow_spans.items():
        codes = targets[metro]
        origins = (profile.origin,) if direction == "outbound" else codes
        destinations = codes if direction == "outbound" else (profile.origin,)
        prefix = "out" if direction == "outbound" else "ret"
        for lo_h, hi_h in _merge_hour_spans(raw_spans):
            tid = f"ow:{prefix}:{metro}:{dep_day.isoformat()}:{lo_h}-{hi_h}"
            tasks.append(
                SearchTask(
                    task_id=tid,
                    direction=direction,
                    origins=origins,
                    destinations=destinations,
                    departure_date=dep_day,
                    earliest_dep_hour=lo_h,
                    latest_dep_hour=hi_h,
                    metro_code=metro,
                    currency=profile.currency,
                    max_stops=profile.max_stops,
                    adults=profile.adults,
                    cabin=profile.cabin,
                )
            )

    return tasks, windows


def build_coverage_summary(
    expected_tasks: list[SearchTask],
    audits: list[TaskAudit],
    *,
    planned_tasks: list[SearchTask] | None = None,
    quotes: list[Quote] | None = None,
) -> CoverageSummary:
    """Count every expected (airport, date, direction, time-window) slot outcome."""
    expected_slots: set[tuple[str, str, Direction, int, int]] = set()
    expected_airports: set[str] = set()
    for task in expected_tasks:
        if task.direction == "round_trip":
            continue
        lo_h = task.earliest_dep_hour if task.earliest_dep_hour is not None else 0
        hi_h = task.latest_dep_hour if task.latest_dep_hour is not None else 23
        remote_codes = task.destinations if task.direction == "outbound" else task.origins
        day_iso = task.departure_date.isoformat()
        for code in remote_codes:
            cleaned = code.strip().upper()
            if len(cleaned) == 3 and cleaned.isalpha():
                expected_slots.add((cleaned, day_iso, task.direction, lo_h, hi_h))
                expected_airports.add(cleaned)

    task_by_id: dict[str, SearchTask] = {t.task_id: t for t in expected_tasks}
    if planned_tasks:
        for t in planned_tasks:
            task_by_id[t.task_id] = t

    audits_by_slot: dict[tuple[str, str, Direction, int, int], list[TaskAudit]] = {}
    for audit in audits:
        if audit.direction == "round_trip" or audit.target == "REGION":
            continue
        task = task_by_id.get(audit.task_id)
        if audit.airport_quotes:
            airports = tuple(
                c.strip().upper()
                for c in audit.airport_quotes
                if len(c.strip()) == 3 and c.strip().isalpha()
            )
        elif task is not None:
            raw_codes = task.destinations if task.direction == "outbound" else task.origins
            airports = tuple(
                c.strip().upper() for c in raw_codes if len(c.strip()) == 3 and c.strip().isalpha()
            )
        else:
            airports = tuple(
                c.strip().upper()
                for c in audit.target.split(",")
                if len(c.strip()) == 3 and c.strip().isalpha()
            )
        if not airports:
            continue

        if task is not None:
            lo_h = task.earliest_dep_hour if task.earliest_dep_hour is not None else 0
            hi_h = task.latest_dep_hour if task.latest_dep_hour is not None else 23
        else:
            m = _HOUR_SPAN_RE.search(audit.task_id)
            if not m:
                continue
            lo_h, hi_h = int(m.group(1)), int(m.group(2))

        for code in airports:
            audits_by_slot.setdefault(
                (code, audit.departure_date, audit.direction, lo_h, hi_h), []
            ).append(audit)

    quote_hours_by_key: dict[tuple[str, str, Direction], list[int]] = {}
    if quotes is not None:
        for q in quotes:
            if not q.legs or q.direction == "round_trip":
                continue
            remote = q.legs[-1].destination if q.direction == "outbound" else q.legs[0].origin
            dep_dt = q.legs[0].departure_local
            quote_hours_by_key.setdefault(
                (remote.strip().upper(), dep_dt.date().isoformat(), q.direction), []
            ).append(dep_dt.hour)

    queried = 0
    empty = 0
    skipped = 0
    failed = 0
    truncated = 0
    active_airports: set[str] = set()

    for slot in sorted(expected_slots):
        ap, day_iso, direction, lo_h, hi_h = slot
        covering = audits_by_slot.get(slot)
        if not covering:
            skipped += 1
            continue
        active_airports.add(ap)
        if any(a.status == "truncated" for a in covering):
            truncated += 1
        elif any(a.status in ("blocked", "error") for a in covering):
            failed += 1
        else:
            if any(ap in a.airport_quotes for a in covering):
                ap_q = sum(a.airport_quotes.get(ap, 0) for a in covering)
            elif quotes is not None:
                ap_q = sum(
                    1
                    for h in quote_hours_by_key.get((ap, day_iso, direction), ())
                    if lo_h <= h <= hi_h
                )
            else:
                ap_q = (
                    sum(a.quotes_found for a in covering)
                    if any(a.status == "ok" for a in covering)
                    else 0
                )
            if ap_q > 0:
                queried += 1
            else:
                empty += 1

    skipped_airports = tuple(sorted(expected_airports - active_airports))
    return CoverageSummary(
        expected_slots=len(expected_slots),
        queried=queried,
        empty=empty,
        skipped=skipped,
        failed=failed,
        truncated=truncated,
        skipped_airports=skipped_airports,
    )
